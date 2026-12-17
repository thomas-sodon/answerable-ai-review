"""Fitting what Answerable posts within GitHub's body limit."""

from __future__ import annotations

from answerable.bodies import (
    MAX_BODY_BYTES,
    OverflowItem,
    ReviewBodyParts,
    clip_bytes,
    clip_chars,
    continuation_bodies,
    continuation_body,
    fit_review_bodies,
    fit_text,
    refused_too_long,
    utf8_len,
)
from answerable.github import GitHubError
from answerable.markers import MAX_PRE_HANDLES
from answerable.sanitize import clean_model_text

OPEN = "<!-- answerable:overflow -->"
CLOSE = "<!-- /answerable:overflow -->"
FOOTER = "\n\n---\n*footer*"


def clean(text: str, one_line: bool) -> str:
    return clean_model_text(text, one_line=one_line).text


def _parts(summary: str = "Summary", items: tuple[OverflowItem, ...] = (), filtered: tuple[str, ...] = ()) -> ReviewBodyParts:
    return ReviewBodyParts(
        summary=summary,
        overflow=items,
        overflow_open="\n\n**Additional findings**:\n" + OPEN,
        overflow_close=CLOSE + "\nhint",
        filtered_heading="\n\n**Filtered**:",
        filtered=filtered,
        footer=FOOTER,
    )


def _item(n: int, *, key: str | None = None, description: str = "d") -> OverflowItem:
    return OverflowItem(
        key=key or f"of-{n:08x}", head=f"- of-{n:08x} **src/module/a.py:{n}** [bug] — ",
        title=f"Title {n}", description=description,
    )


def test_clip_bytes_fits_and_closes_what_it_cut() -> None:
    text = "start `" + "x" * 500 + "` end"
    out = clip_bytes(text, 100, clean)
    assert utf8_len(out) <= 100
    assert out.endswith("*(clipped)*")
    # Cut inside the code span; cleaning again leaves no backtick unpaired.
    assert clean(out, False) == out


def test_clip_bytes_counts_bytes_not_characters() -> None:
    out = clip_bytes("é" * 1000, 101, clean)
    assert utf8_len(out) <= 101
    assert clip_bytes("short", 100, clean) == "short"
    assert clip_bytes("x" * 50, 3, clean) == ""


def test_clip_chars_marks_one_line_cuts() -> None:
    assert clip_chars("abcdef", 3, clean, one_line=True) == "abc …"
    assert clip_chars("abc", 3, clean, one_line=True) == "abc"
    assert clip_chars("abc", None, clean, one_line=True) == "abc"
    assert clip_chars("abc", 0, clean, one_line=True) == ""


def test_small_review_is_one_body_in_the_usual_layout() -> None:
    fitted = fit_review_bodies(_parts(items=(_item(1),), filtered=("- f",)), clean)
    assert fitted.continuations == ()
    assert fitted.main == (
        "Summary\n\n\n**Additional findings**:\n" + OPEN + "\n- of-00000001 **src/module/a.py:1** [bug] — Title 1: d\n"
        + CLOSE + "\nhint\n\n\n**Filtered**:\n- f\n\n\n---\n*footer*"
    )


def test_long_summary_is_clipped_never_the_markers() -> None:
    parts = _parts(summary="word " * 40_000, items=(_item(1),))
    fitted = fit_review_bodies(parts, clean)
    body = fitted.main
    assert utf8_len(body) <= MAX_BODY_BYTES
    assert OPEN in body and CLOSE in body
    assert "- of-00000001 **src/module/a.py:1** [bug] — Title 1: d" in body
    assert body.endswith(FOOTER)
    assert "*(clipped)*" in body


def test_long_descriptions_are_clipped_before_findings_move() -> None:
    items = tuple(_item(n, description="long " * 400) for n in range(60))
    fitted = fit_review_bodies(_parts(items=items), clean)
    assert fitted.continuations == ()
    assert utf8_len(fitted.main) <= MAX_BODY_BYTES
    assert fitted.main.count("- of-") == 60


def test_too_many_findings_go_to_continuation_bodies() -> None:
    items = tuple(_item(n, description="x" * 900) for n in range(400))
    fitted = fit_review_bodies(_parts(items=items), clean, max_bytes=20_000)
    # Even with every description dropped, 400 lines are more than 20 kB.
    assert fitted.continuations
    bodies = [fitted.main, *(continuation_body(_parts(items=items), list(c)) for c in fitted.continuations)]
    for body in bodies:
        assert utf8_len(body) <= 20_000
        assert body.count(OPEN) == 1 and body.count(CLOSE) == 1
        assert body.endswith(FOOTER)
    assert "listed in the reviews that follow" in fitted.main
    # Every finding is in exactly one body.
    handles = [line.split()[1] for body in bodies for line in body.splitlines() if line.startswith("- of-")]
    assert sorted(handles) == sorted(f"of-{n:08x}" for n in range(400))
    # Split bodies show the descriptions again, clipped.
    assert "x" * 900 in bodies[1]


def test_lines_that_share_a_key_stay_in_one_body() -> None:
    items = tuple(_item(n, key=f"k{n // 4}", description="y" * 700) for n in range(200))
    fitted = fit_review_bodies(_parts(items=items), clean, max_bytes=12_000)
    groups = [list(fitted.main.splitlines()), *(list(c) for c in fitted.continuations)]
    owner: dict[str, int] = {}
    for index, lines in enumerate(groups):
        for line in lines:
            if line.startswith("- of-"):
                key = f"k{int(line.split()[1][3:], 16) // 4}"
                assert owner.setdefault(key, index) == index


def _pre_of(body: str, items: tuple[OverflowItem, ...]) -> set[str]:
    pre = {item.pre for item in items if item.pre}
    return {line.split()[1] for line in body.splitlines() if line.startswith("- of-")} & pre


def test_no_body_holds_more_pre_existing_lines_than_a_pre_list_names() -> None:
    # Small enough for one body by size; too many pre-existing handles for one marker.
    items = tuple(
        OverflowItem(
            key=f"of-{n:08x}", head=f"- of-{n:08x} **a.py:{n}** [bug] — ", title=f"T{n}",
            description="d", pre=f"of-{n:08x}" if n % 5 else "",
        )
        for n in range(3 * MAX_PRE_HANDLES)
    )
    parts = _parts(items=items)
    fitted = fit_review_bodies(parts, clean)
    bodies = [fitted.main, *(continuation_body(parts, list(c)) for c in fitted.continuations)]
    assert len(bodies) > 1
    assert all(len(_pre_of(body, items)) <= MAX_PRE_HANDLES for body in bodies)
    assert all(utf8_len(body) <= MAX_BODY_BYTES for body in bodies)
    handles = [line.split()[1] for body in bodies for line in body.splitlines() if line.startswith("- of-")]
    assert sorted(handles) == sorted(item.key for item in items)
    # Within the cap, one body holds them all, as before.
    few = items[: MAX_PRE_HANDLES + MAX_PRE_HANDLES // 4]
    assert fit_review_bodies(_parts(items=few), clean).continuations == ()


def test_pre_existing_lines_that_share_a_key_stay_in_one_body() -> None:
    items = tuple(
        OverflowItem(
            key=f"k{n // 3}", head=f"- of-{n:08x} **a.py:{n}** [bug] — ", title=f"T{n}",
            description="d", pre=f"of-{n:08x}",
        )
        for n in range(150)
    )
    parts = _parts(items=items)
    fitted = fit_review_bodies(parts, clean)
    bodies = [fitted.main, *(continuation_body(parts, list(c)) for c in fitted.continuations)]
    owner: dict[str, int] = {}
    for index, body in enumerate(bodies):
        assert len(_pre_of(body, items)) <= MAX_PRE_HANDLES
        for line in body.splitlines():
            if line.startswith("- of-"):
                assert owner.setdefault(f"k{int(line.split()[1][3:], 16) // 3}", index) == index


def test_continuation_bodies_split_lines_within_the_limit() -> None:
    lines = [f"- of-{n:08x} **a.py:{n}** [bug] — t: " + "z" * 200 for n in range(100)]
    bodies = continuation_bodies(_parts(), lines, max_bytes=5_000)
    assert len(bodies) > 1
    assert all(utf8_len(b) <= 5_000 and OPEN in b and CLOSE in b for b in bodies)
    assert sum(b.count("- of-") for b in bodies) == 100


def test_fit_text_clips_at_the_end() -> None:
    assert utf8_len(fit_text("a" * 70_000, clean)) <= MAX_BODY_BYTES
    assert fit_text("short", clean) == "short"


def test_too_long_refusal_is_recognised() -> None:
    too_long = GitHubError(
        "gh command failed (exit 1): ['gh', 'api']\nstderr: gh: Validation Failed (HTTP 422)\n"
        'stdout: {"errors":["Body is too long (maximum is 65536 characters)"]}',
        status=422,
    )
    assert refused_too_long(too_long)
    assert not refused_too_long(GitHubError("Body is too long", status=500))
    assert not refused_too_long(GitHubError("Validation Failed: commit_id", status=422))
    # The command line, which could hold any text, is not read.
    assert not refused_too_long(GitHubError("gh command failed: too long\nstderr: (HTTP 422)", status=422))
