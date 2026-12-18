"""Exclusions and path instructions in the settings (answerable.rules)."""

from __future__ import annotations

from typing import Any

import pytest

from answerable.rules import (
    MAX_GLOBS,
    MAX_RULE_CHARS,
    MAX_RULES,
    glob_problem,
    parse_exclusions,
    parse_path_instructions,
    split_given_id,
)


class TestSplitGivenId:
    @pytest.mark.parametrize(("text", "expected"), [
        ("[no-docs] Missing docstrings", ("no-docs", "Missing docstrings")),
        ("  [E7]   padded  ", ("E7", "padded")),
        ("[x] a checkbox stays text", ("", "[x] a checkbox stays text")),
        ("[1abc] an id starts with a letter", ("", "[1abc] an id starts with a letter")),
        ("[a b] no spaces in an id", ("", "[a b] no spaces in an id")),
        ("[" + "a" * 33 + "] too long", ("", "[" + "a" * 33 + "] too long")),
        ("[ok]no space after the id", ("", "[ok]no space after the id")),
        ("plain text", ("", "plain text")),
    ])
    def test_splits_only_a_well_formed_id(self, text: str, expected: tuple[str, str]) -> None:
        assert split_given_id(text) == expected


class TestParseExclusions:
    def test_text_is_one_exclusion_per_line_never_split_on_commas(self) -> None:
        assert parse_exclusions("Missing docstrings, anywhere\n\n[gen] Generated code\n") == [
            {"id": "", "text": "Missing docstrings, anywhere", "paths": []},
            {"id": "gen", "text": "Generated code", "paths": []},
        ]

    def test_a_list_holds_lines_and_tables(self) -> None:
        value: list[Any] = [
            "[a1] One",
            {"text": "Two", "paths": ["gen/**", " "]},
            {"id": "b2", "text": "Three", "paths": "docs/**"},
        ]
        assert parse_exclusions(value) == [
            {"id": "a1", "text": "One", "paths": []},
            {"id": "", "text": "Two", "paths": ["gen/**"]},
            {"id": "b2", "text": "Three", "paths": ["docs/**"]},
        ]

    @pytest.mark.parametrize("value", [
        42,
        [42],
        [{"text": "x", "other": 1}],  # unknown key
        [{"id": "x y", "text": "t"}],  # bad id
        [{"id": "ok"}],  # no text
        [{"text": "   "}],
        [{"text": "t", "paths": [1]}],
        [{"text": "t", "paths": {"a": 1}}],
        [{"text": "t", "paths": ["a\\b"]}],
        [{"text": "t", "paths": ["a" * 600]}],
        [{"text": "t", "paths": [f"g{i}/**" for i in range(MAX_GLOBS + 1)]}],
        ["x" * (MAX_RULE_CHARS + 1)],
        ["bell \x07 character"],
        ["[same] one", "[SAME] two"],  # ids are unique, ignoring case
        [f"rule {i}" for i in range(MAX_RULES + 1)],
    ])
    def test_refuses_what_is_not_an_exclusion(self, value: Any) -> None:
        with pytest.raises(ValueError):
            parse_exclusions(value)

    def test_a_reason_never_quotes_the_value(self) -> None:
        with pytest.raises(ValueError) as exc:
            parse_exclusions([{"text": "SECRET-TEXT", "other": "SECRET-VALUE"}])
        assert "SECRET" not in str(exc.value)


class TestParsePathInstructions:
    def test_reads_tables(self) -> None:
        value = [
            {"paths": ["migrations/**"], "instructions": " Reversible. "},
            {"id": "api", "paths": "api/**", "instructions": "Versioned."},
        ]
        assert parse_path_instructions(value) == [
            {"id": "", "paths": ["migrations/**"], "instructions": "Reversible."},
            {"id": "api", "paths": ["api/**"], "instructions": "Versioned."},
        ]

    @pytest.mark.parametrize("value", [
        "migrations/**: reversible",  # text is not a table
        ["text"],
        [{"instructions": "no paths"}],
        [{"paths": [], "instructions": "empty paths"}],
        [{"paths": ["a/**"]}],
        [{"paths": ["a/**"], "instructions": "x", "extra": 1}],
        [{"id": "p", "paths": ["a/**"], "instructions": "x"},
         {"id": "P", "paths": ["b/**"], "instructions": "y"}],
    ])
    def test_refuses_what_is_not_a_path_instruction(self, value: Any) -> None:
        with pytest.raises(ValueError):
            parse_path_instructions(value)


@pytest.mark.parametrize(("glob", "ok"), [
    ("src/**", True), ("/", False), ("", False), ("a\\b", False), ("a\tb", False),
])
def test_glob_problem(glob: str, ok: bool) -> None:
    assert (glob_problem(glob) is None) is ok
