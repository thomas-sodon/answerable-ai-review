"""linguist-generated from a .gitattributes file, matched as git matches it."""

from __future__ import annotations

import pytest

from answerable.gitattributes import GitAttributes, compile_pattern


def _set(text: str, path: str) -> bool:
    return GitAttributes.parse(text).is_set(path)


class TestPatterns:
    @pytest.mark.parametrize(("pattern", "path", "matches"), [
        ("*.pb.go", "api.pb.go", True),
        ("*.pb.go", "a/b/api.pb.go", True),          # no slash: any depth
        ("gen/*.ts", "gen/a.ts", True),
        ("gen/*.ts", "src/gen/a.ts", False),         # a slash: from the root
        ("/gen/*.ts", "gen/a.ts", True),
        ("gen/*.ts", "gen/sub/a.ts", False),         # * stays in a directory
        ("gen/**", "gen/sub/a.ts", True),
        ("**/gen/*.ts", "a/b/gen/x.ts", True),
        ("**/gen/*.ts", "gen/x.ts", True),
        ("a/**/b.ts", "a/b.ts", True),
        ("a/**/b.ts", "a/x/y/b.ts", True),
        ("gen/", "gen/a.ts", False),                 # a directory pattern matches no file
        ("API.pb.go", "api.pb.go", False),           # case counts
        ("file?.ts", "file1.ts", True),
        ("file?.ts", "file/.ts", False),
        ("f[0-9].ts", "f7.ts", True),
        ("f[!0-9].ts", "f7.ts", False),
        ("f[!0-9].ts", "fa.ts", True),
        (r"\*.ts", "*.ts", True),
        (r"\*.ts", "a.ts", False),
        ("a**b", "axxb", True),
        ("a**b", "ax/xb", False),
    ])
    def test_matching(self, pattern: str, path: str, matches: bool) -> None:
        regex = compile_pattern(pattern)
        assert (regex is not None and regex.fullmatch(path) is not None) is matches

    def test_unclosed_class_is_literal(self) -> None:
        regex = compile_pattern("a[b")
        assert regex is not None and regex.fullmatch("a[b")


class TestAttribute:
    def test_set_and_unset(self) -> None:
        assert _set("*.ts linguist-generated\n", "a.ts")
        assert _set("*.ts linguist-generated=true\n", "a.ts")
        assert _set("*.ts linguist-generated=1\n", "a.ts")
        assert not _set("*.ts linguist-generated=false\n", "a.ts")
        assert not _set("*.ts -linguist-generated\n", "a.ts")
        assert not _set("*.ts text eol=lf\n", "a.ts")

    def test_last_match_wins(self) -> None:
        text = "gen/** linguist-generated\ngen/keep.ts -linguist-generated\n"
        assert _set(text, "gen/a.ts")
        assert not _set(text, "gen/keep.ts")
        assert _set("x.ts -linguist-generated\n*.ts linguist-generated\n", "x.ts")
        assert not _set("*.ts linguist-generated\n*.ts !linguist-generated\n", "x.ts")

    def test_last_token_on_a_line_wins(self) -> None:
        assert not _set("*.ts linguist-generated -linguist-generated\n", "a.ts")

    def test_ignored_lines(self) -> None:
        text = (
            "# *.ts linguist-generated\n"
            "!*.ts linguist-generated\n"
            "[attr]gen linguist-generated\n"
            "\n"
            "dir/ linguist-generated\n"
        )
        attributes = GitAttributes.parse(text)
        assert attributes.rules == ()
        assert not attributes.is_set("a.ts")
        assert not attributes.is_set("dir/a.ts")

    def test_quoted_patterns(self) -> None:
        assert _set('"my file.ts" linguist-generated\n', "my file.ts")
        assert _set('"tab\\there.ts" linguist-generated\n', "tab\there.ts")
        assert _set('"\\303\\251.ts" linguist-generated\n', "\u00e9.ts")
        assert not _set('"unclosed.ts linguist-generated\n', "unclosed.ts")

    def test_crlf_and_tabs(self) -> None:
        assert _set("*.ts\tlinguist-generated\r\n", "a.ts")

    def test_digest_tracks_the_text(self) -> None:
        a = GitAttributes.parse("*.ts linguist-generated\n")
        b = GitAttributes.parse("*.ts linguist-generated\n# changed\n")
        assert a.digest != b.digest
        assert a.digest == GitAttributes.parse("*.ts linguist-generated\n").digest
