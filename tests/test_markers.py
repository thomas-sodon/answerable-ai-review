"""Hidden markers: how they are written, read back, signed and checked."""

from __future__ import annotations

import pytest

from answerable import markers
from answerable.markers import (
    FINDING_MARKER,
    MAX_PRE_HANDLES,
    MAX_REVIEW_MARKER_BYTES,
    REVIEW_MARKER,
    ReviewStamp,
    diff_hash,
    finding_marker,
    has_marker,
    mac_matches,
    parse_marker,
    render_marker,
    strip_markers,
    text_hash,
)

KEY = "k" * 32
SHA = "0123456789abcdef0123456789abcdef01234567"


class TestFindingMarker:
    def test_round_trip(self) -> None:
        line = finding_marker("bug", "security", pre_existing=True)
        assert line == "<!-- answerable:finding v=1 sev=bug cat=security pre=1 -->"
        marker = parse_marker(f"🐛 **Title**\n\ntext\n{line}", FINDING_MARKER)
        assert marker is not None
        assert marker.get("sev") == "bug"
        assert marker.flag("pre") is True

    @pytest.mark.parametrize("bad", ["a b", "x-->", "<!--", "", "-- >"])
    def test_a_value_outside_the_grammar_is_replaced(self, bad: str) -> None:
        line = finding_marker(bad, bad)
        assert "sev=suggestion cat=other" in line
        assert line.count("-->") == 1

    def test_render_refuses_a_field_outside_the_grammar(self) -> None:
        with pytest.raises(ValueError):
            render_marker(FINDING_MARKER, (("sev", "bug -->"),))
        with pytest.raises(ValueError):
            render_marker(FINDING_MARKER, (("Sev", "bug"),))
        with pytest.raises(ValueError):
            render_marker("other", ())


class TestParseMarker:
    def test_only_the_last_line_counts(self) -> None:
        body = (
            "<!-- answerable:review v=1 inline=9 -->\n"
            "text\n"
            "<!-- answerable:review v=1 inline=2 -->\n"
        )
        marker = parse_marker(body, REVIEW_MARKER)
        assert marker is not None
        assert marker.get_int("inline") == 2

    def test_tolerant_of_unknown_keys_and_stray_tokens(self) -> None:
        body = "<!-- answerable:review v=1 junk future=x inline=3 =bad Bad=1 -->"
        marker = parse_marker(body, REVIEW_MARKER)
        assert marker is not None
        assert marker.get_int("inline") == 3
        assert marker.get("future") == "x"
        assert marker.get("Bad") is None

    def test_a_missing_key_is_none(self) -> None:
        marker = parse_marker("<!-- answerable:review v=1 -->", REVIEW_MARKER)
        assert marker is not None
        assert marker.get_int("inline") is None
        assert marker.flag("complete") is None

    @pytest.mark.parametrize("body", [
        "<!-- answerable:review v=2 inline=1 -->",
        "<!-- answerable:review inline=1 -->",
        "<!-- answerable:reviewer v=1 -->",
        "<!-- answerable:finding v=1 -->",
        "no marker",
        "<!-- answerable:review v=1",
        None,
        42,
    ])
    def test_another_version_or_kind_is_no_marker(self, body: object) -> None:
        assert parse_marker(body, REVIEW_MARKER) is None

    @pytest.mark.parametrize("value", ["-1", "1e3", "\u0663", "1234567890", "", "x"])
    def test_get_int_takes_only_short_ascii_digits(self, value: str) -> None:
        marker = parse_marker(f"<!-- answerable:review v=1 inline={value} -->", REVIEW_MARKER)
        assert marker is None or marker.get_int("inline") is None

    def test_flag_is_zero_or_one(self) -> None:
        marker = parse_marker("<!-- answerable:review v=1 complete=yes -->", REVIEW_MARKER)
        assert marker is not None
        assert marker.flag("complete") is None

    def test_strip_markers_removes_only_well_formed_lines(self) -> None:
        body = f"text\n{finding_marker('nit')}\n<!-- other -->"
        assert strip_markers(body) == "text\n\n<!-- other -->"


class TestHasMarker:
    @pytest.mark.parametrize("line", [
        "<!-- answerable:review v=1 sha=- inline=0 -->",
        "<!-- answerable:review v=2 something -->",
        "  <!-- answerable:review -->  ",
    ])
    def test_any_version_counts(self, line: str) -> None:
        assert has_marker(f"Summary\n\n{line}\n---", REVIEW_MARKER)

    @pytest.mark.parametrize("body", [
        "", None, "Summary", "<!-- answerable:reviewer v=1 -->", "<!-- answerable:finding v=1 sev=bug -->",
        "text <!-- answerable:review v=1 --> text", "<!-- answerable:review v=1",
    ])
    def test_anything_else_does_not(self, body: object) -> None:
        assert not has_marker(body, REVIEW_MARKER)


class TestDiffHash:
    DIFF = (
        "diff --git a/x b/x\n"
        "index 1111111..2222222 100644\n"
        "--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n"
    )

    def test_index_lines_do_not_count(self) -> None:
        other = self.DIFF.replace("1111111..2222222", "3333333..4444444")
        assert diff_hash(self.DIFF) == diff_hash(other)

    def test_a_diff_of_plain_lines_hashes_as_before(self) -> None:
        # Markers written before lines were split only at "\n" still match.
        assert diff_hash(self.DIFF) == "c3583e795c3c0689ffd2e8420d07753c213c13f65ea338f2c5ac747c02048753"

    @pytest.mark.parametrize("cut", ["\r", "\u2028", "\u2029", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85"])
    def test_text_after_a_character_git_keeps_in_the_line_counts(self, cut: str) -> None:
        # git ends a line only at "\n"; Python's splitlines also ends one at these.
        hidden = self.DIFF.replace("+b\n", f"+b{cut}index 3333333..4444444 100644\n")
        assert diff_hash(hidden) != diff_hash(self.DIFF)
        code = self.DIFF.replace("+b\n", f"+b{cut}index = __import__('os').system('id')\n")
        assert diff_hash(code) != diff_hash(self.DIFF)

    def test_a_carriage_return_counts(self) -> None:
        assert diff_hash(self.DIFF.replace("+b\n", "+b\r\n")) != diff_hash(self.DIFF)

    def test_only_a_file_headers_index_line_is_left_out(self) -> None:
        # A line after a hunk is not a header line, whatever it starts with.
        assert diff_hash(self.DIFF + "index 5555555..6666666\n") != diff_hash(self.DIFF)
        # An index line of a second file's header is.
        second = "diff --git a/y b/y\n{}--- a/y\n+++ b/y\n@@ -1 +1 @@\n-c\n+d\n"
        assert diff_hash(self.DIFF + second.format("index 5555555..6666666 100755\n")) == diff_hash(
            self.DIFF + second.format(""),
        )

    def test_a_header_line_that_only_starts_like_an_index_line_counts(self) -> None:
        other = self.DIFF.replace("index 1111111..2222222 100644", "index 1111111..2222222 100644 x")
        assert diff_hash(other) != diff_hash(self.DIFF)

    def test_a_changed_line_counts(self) -> None:
        assert diff_hash(self.DIFF) != diff_hash(self.DIFF.replace("+b", "+c"))


def _review_body(stamp: ReviewStamp, above: str = "Summary\n\nfindings", **counts: int) -> str:
    line = stamp.line(inline=counts.get("inline", 2), overflow=counts.get("overflow", 1), body_above=above)
    return f"{above}\n{line}\n\n---\nfooter"


class TestReviewStamp:
    def test_unsigned_without_a_key(self) -> None:
        body = _review_body(ReviewStamp(sha=SHA, patch="a" * 64, cfg="b" * 64, complete=True))
        marker = parse_marker(body, REVIEW_MARKER)
        assert marker is not None
        assert marker.get("mac") is None
        assert marker.get("sha") == SHA
        assert marker.get("mb") == "-"
        assert marker.flag("complete") is True
        assert (marker.get_int("inline"), marker.get_int("overflow")) == (2, 1)
        assert not mac_matches(KEY, marker, body, repo="o/r", pr=1)

    def test_signed_with_a_key_and_checked(self) -> None:
        stamp = ReviewStamp(sha=SHA, repo="O/R", pr=7, key=KEY)
        body = _review_body(stamp)
        marker = parse_marker(body, REVIEW_MARKER)
        assert marker is not None
        assert marker.get("mac")
        assert mac_matches(KEY, marker, body, repo="o/r", pr=7)

    @pytest.mark.parametrize("change", [
        lambda b: b.replace("findings", "nothing"),          # body above changed
        lambda b: b.replace("inline=2", "inline=0"),         # a field changed
        lambda b: b.replace(" -->", " extra=1 -->", 1),      # a field added
    ])
    def test_any_change_breaks_the_mac(self, change: object) -> None:
        body = _review_body(ReviewStamp(sha=SHA, repo="o/r", pr=7, key=KEY))
        changed = change(body)  # type: ignore[operator]
        marker = parse_marker(changed, REVIEW_MARKER)
        assert marker is not None
        assert not mac_matches(KEY, marker, changed, repo="o/r", pr=7)

    def test_the_mac_is_bound_to_repo_pr_and_key(self) -> None:
        body = _review_body(ReviewStamp(repo="o/r", pr=7, key=KEY))
        marker = parse_marker(body, REVIEW_MARKER)
        assert marker is not None
        assert not mac_matches(KEY, marker, body, repo="o/r", pr=8)
        assert not mac_matches(KEY, marker, body, repo="o/other", pr=7)
        assert not mac_matches("x" * 32, marker, body, repo="o/r", pr=7)
        assert not mac_matches("", marker, body, repo="o/r", pr=7)

    @pytest.mark.parametrize("value", ["HEAD", "abc", "g" * 40, "a b", "-->"])
    def test_a_fact_that_is_not_a_digest_is_unknown(self, value: str) -> None:
        line = ReviewStamp(sha=value, patch=value).line(inline=0, overflow=0, body_above="")
        marker = parse_marker(line, REVIEW_MARKER)
        assert marker is not None
        assert marker.get("sha") == "-"
        assert marker.get("patch") == "-"

    def test_it_says_whether_open_issues_held_findings_back(self) -> None:
        for tracked, value in ((False, False), (True, True)):
            line = ReviewStamp(tracked=tracked).line(inline=0, overflow=0, body_above="")
            marker = parse_marker(line, REVIEW_MARKER)
            assert marker is not None
            assert marker.flag("tracked") is value

    def test_it_says_whether_findings_were_left_out_past_max_findings(self) -> None:
        for capped, value in ((False, False), (True, True)):
            line = ReviewStamp(capped=capped).line(inline=0, overflow=0, body_above="")
            marker = parse_marker(line, REVIEW_MARKER)
            assert marker is not None
            assert marker.flag("capped") is value

    def test_counts_are_clamped(self) -> None:
        line = ReviewStamp().line(inline=-5, overflow=10**12, body_above="")
        marker = parse_marker(line, REVIEW_MARKER)
        assert marker is not None
        assert marker.get_int("inline") == 0
        assert marker.get_int("overflow") == markers._MAX_COUNT

    def test_no_line_is_longer_than_the_room_kept_for_it(self) -> None:
        stamp = ReviewStamp(
            sha="f" * 64, patch="f" * 64, merge_base="f" * 64, text="f" * 64, cfg="f" * 64,
            complete=True, repo="o/r", pr=10**9, key=KEY,
        )
        line = stamp.line(
            inline=10**12, overflow=10**12, body_above="x" * 1000, end=True,
            pre=[f"of-{n:08x}" for n in range(MAX_PRE_HANDLES)],
        )
        for field in ("text=" + "f" * 64, "end=1", "pre=of-", "mac="):
            assert f" {field}" in line
        assert len(line.encode()) <= MAX_REVIEW_MARKER_BYTES


def test_the_text_hash_tells_every_title_and_description_apart() -> None:
    assert text_hash("ab", "c") == text_hash("ab", "c")
    assert len({text_hash("ab", "c"), text_hash("a", "bc"), text_hash("", "abc"), text_hash("abc", "")}) == 4
    assert text_hash("\ud800", "") != text_hash("", "\ud800")  # a lone surrogate does not raise
    for title, body in ((None, "b"), ("t", None), (1, "b")):
        assert text_hash(title, body) == "-"
