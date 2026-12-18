"""Team rules in the settings: exclusions and path instructions.

The settings table holds both as lists of plain dicts, so they compare, hash
and serialize like any other setting; :mod:`answerable.instructions` turns
them into the objects the prompts use.

An exclusion is a line of text, ``[id] text`` to give it an id, or, in a
settings file, a table ``{id, text, paths}``.  A path instruction is a table
``{paths, instructions, id}`` in a settings file.  Reasons never quote the
value, as :func:`answerable.settings.coerce` promises.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

# A rule id: a letter, then letters, digits, ``.``, ``_`` or ``-`` (2 to 32).
RULE_ID_RE = re.compile(r"[A-Za-z][A-Za-z0-9._-]{1,31}")
# ``[id] text``: one character ids are left alone, so ``[x] done`` stays text.
_GIVEN_ID_RE = re.compile(r"\[(" + RULE_ID_RE.pattern + r")\][ \t]+(\S.*)", re.DOTALL)

MAX_RULES = 50
MAX_RULE_CHARS = 2_000
MAX_PATH_INSTRUCTION_CHARS = 4_000
MAX_GLOBS = 20


def glob_problem(value: str) -> str | None:
    """Why *value* is not a path glob, or ``None``."""
    if len(value) > 512:
        return "has a glob longer than 512 characters"
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return "has a glob with a control character"
    if "\\" in value:
        return "has a glob with a backslash; use forward slashes"
    if not value.strip("/"):
        return "has an empty glob"
    return None


def split_given_id(text: str) -> tuple[str, str]:
    """``("id", "text")`` for ``"[id] text"``; ``("", text)`` otherwise."""
    match = _GIVEN_ID_RE.fullmatch(text.strip())
    if match is None:
        return "", text.strip()
    return match.group(1), match.group(2).strip()


def _text(value: object, limit: int, what: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{what} is not text")
    text = value.strip()
    if not text:
        raise ValueError(f"{what} is empty")
    if len(text) > limit:
        raise ValueError(f"{what} is longer than {limit} characters")
    if any((ord(ch) < 32 and ch not in "\n\t\r") or ord(ch) == 127 for ch in text):
        raise ValueError(f"{what} contains a control character")
    return text


def _rule_id(value: object, what: str) -> str:
    if value is None or value == "":
        return ""
    if not isinstance(value, str) or not RULE_ID_RE.fullmatch(value.strip()):
        raise ValueError(f"{what} has an id that is not 2 to 32 letters, digits, '.', '_' or '-'")
    return value.strip()


def _globs(value: object, what: str, *, required: bool) -> list[str]:
    if isinstance(value, str):
        items: list[object] = [value]
    elif isinstance(value, list | tuple):
        items = list(value)
    elif value is None and not required:
        items = []
    else:
        raise ValueError(f"{what} has paths that are not a list of globs")
    globs: list[str] = []
    for item in items:
        if not isinstance(item, str):
            raise ValueError(f"{what} has paths that are not a list of globs")
        if not item.strip():
            continue
        problem = glob_problem(item.strip())
        if problem:
            raise ValueError(f"{what} {problem}")
        globs.append(item.strip())
    if required and not globs:
        raise ValueError(f"{what} has no paths")
    if len(globs) > MAX_GLOBS:
        raise ValueError(f"{what} has more than {MAX_GLOBS} globs")
    return globs


def _check_ids(entries: list[dict[str, Any]], what: str) -> None:
    seen: set[str] = set()
    for entry in entries:
        ident = entry["id"].lower()
        if ident and ident in seen:
            raise ValueError(f"two {what} have the same id")
        seen.add(ident)
    if len(entries) > MAX_RULES:
        raise ValueError(f"more than {MAX_RULES} {what}")


def _check_keys(item: Mapping[Any, Any], allowed: frozenset[str], what: str) -> None:
    if any(not isinstance(key, str) or key not in allowed for key in item):
        raise ValueError(f"{what} has a key other than " + ", ".join(sorted(allowed)))


_EXCLUSION_KEYS = frozenset({"id", "text", "paths"})
_PATH_INSTRUCTION_KEYS = frozenset({"id", "paths", "instructions"})


def parse_exclusions(value: Any) -> list[dict[str, Any]]:
    """``[{"id", "text", "paths"}]`` from *value*, or :class:`ValueError`.

    Text (a flag, a variable) holds one exclusion per line, never split on
    commas.  A list holds lines and, from a settings file, tables.  ``id`` is
    ``""`` when none was given.
    """
    if isinstance(value, str):
        items: list[Any] = [line for line in value.splitlines() if line.strip()]
    elif isinstance(value, list | tuple):
        items = list(value)
    else:
        raise ValueError("not text or a list of exclusions")
    entries: list[dict[str, Any]] = []
    for item in items:
        if isinstance(item, str):
            given, text = split_given_id(item)
            entries.append({
                "id": given, "text": _text(text, MAX_RULE_CHARS, "an exclusion"), "paths": [],
            })
        elif isinstance(item, Mapping):
            _check_keys(item, _EXCLUSION_KEYS, "an exclusion")
            entries.append({
                "id": _rule_id(item.get("id"), "an exclusion"),
                "text": _text(item.get("text"), MAX_RULE_CHARS, "an exclusion"),
                "paths": _globs(item.get("paths"), "an exclusion", required=False),
            })
        else:
            raise ValueError("has an exclusion that is neither text nor a table")
    _check_ids(entries, "exclusions")
    return entries


def parse_path_instructions(value: Any) -> list[dict[str, Any]]:
    """``[{"id", "paths", "instructions"}]`` from a list of tables, or :class:`ValueError`."""
    if not isinstance(value, list | tuple):
        raise ValueError("not a list of tables with paths and instructions")
    entries: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, Mapping):
            raise ValueError("has an entry that is not a table with paths and instructions")
        _check_keys(item, _PATH_INSTRUCTION_KEYS, "a path instruction")
        entries.append({
            "id": _rule_id(item.get("id"), "a path instruction"),
            "paths": _globs(item.get("paths"), "a path instruction", required=True),
            "instructions": _text(
                item.get("instructions"), MAX_PATH_INSTRUCTION_CHARS, "a path instruction",
            ),
        })
    _check_ids(entries, "path instructions")
    return entries
