"""The workflow examples in README.md and docs/REFERENCE.md, and what they say.

The YAML blocks are read without a YAML library: each check reads only the
lines it needs.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
DOCS = {name: (ROOT / name).read_text(encoding="utf-8") for name in ("README.md", "docs/REFERENCE.md")}


def _yaml_blocks(text: str) -> list[str]:
    return re.findall(r"^```ya?ml\n(.*?)^```$", text, re.MULTILINE | re.DOTALL)


def _all_yaml_blocks() -> list[tuple[str, int, str]]:
    return [(name, n, block) for name, text in DOCS.items() for n, block in enumerate(_yaml_blocks(text))]


def _plain_scalar_problem(value: str) -> str | None:
    """Why the YAML value *value*, as written after ``key: ``, does not parse; ``None`` if it does.

    Only plain (unquoted) scalars are checked. One can't start with ``@``,
    a backtick or ``%``, can't hold ``": "`` or end with ``:``, and the text
    after ``" #"`` is a comment.
    """
    if not value or value[0] in "'\"[{|>&*!#":
        return None
    if value[0] in "@`%":
        return f"a plain scalar can't start with {value[0]!r}; quote it"
    text = value.split(" #", 1)[0].rstrip()
    if ": " in text or text.endswith(":"):
        return "a plain scalar can't hold ': ' or end with ':'; quote it or use a block scalar"
    return None


_KEY_LINE = re.compile(r"^(?P<indent> *)(?P<item>(?:- +)*)(?P<key>[A-Za-z_][\w.-]*):(?:[ \t]+(?P<value>.*))?$")


def _yaml_problems(block: str) -> list[str]:
    """What keeps the YAML *block* from parsing, as far as its ``key: value`` lines show."""
    problems: list[str] = []
    scalar_indent: int | None = None  # the key's indent while inside its block scalar
    for number, line in enumerate(block.splitlines(), 1):
        indent = len(line) - len(line.lstrip(" "))
        if scalar_indent is not None:
            if not line.strip() or indent > scalar_indent:
                continue
            scalar_indent = None
        if line[indent:indent + 1] == "\t":
            problems.append(f"line {number}: a tab in the indentation")
        match = _KEY_LINE.match(line)
        if not match:
            continue
        value = (match.group("value") or "").strip()
        if re.fullmatch(r"[|>][-+0-9]*", value.split(" #", 1)[0].strip()):
            scalar_indent = len(match.group("indent")) + len(match.group("item"))
            continue
        problem = _plain_scalar_problem(value)
        if problem:
            problems.append(f"line {number}: {line.strip()!r}: {problem}")
    return problems


class TestYamlExamples:
    @pytest.mark.parametrize(("doc", "index", "block"), _all_yaml_blocks(),
                             ids=[f"{d}#{i}" for d, i, _ in _all_yaml_blocks()])
    def test_parses(self, doc: str, index: int, block: str) -> None:
        # GitHub rejects a workflow that does not parse, and runs none of it.
        assert _yaml_problems(block) == []

    def test_the_check_finds_a_colon_in_a_plain_scalar(self) -> None:
        bad = '      - if: always()\n        run: echo "Answerable: $RESULT"\n'
        assert len(_yaml_problems(bad)) == 1
        good = (
            "      - run: |\n          echo \"Answerable: $RESULT\"\n"
            "        name: 'a: b'\n        if: ${{ always() }}\n"
        )
        assert _yaml_problems(good) == []
