"""Read one attribute from a ``.gitattributes`` file, as git matches it.

Used for ``gitattributes_filter = "generated"``: files the default branch's
root ``.gitattributes`` marks ``linguist-generated`` are left out of the
review, as GitHub folds them in a pull request's diff.  Only the root file
is read; ``.gitattributes`` files in subdirectories are not.

Matching follows git: a pattern without ``/`` matches a file name at any
depth; a pattern with one (a leading ``/`` included) is relative to the
repository root; ``*`` and ``?`` stay within a directory; ``**/``, ``/**``
and ``/**/`` cross directories; a pattern ending in ``/`` names a directory
and matches no file (``dir/**`` does); negative patterns (``!x``) and macro
lines (``[attr]x``) are ignored.  Case counts.  The last line that matches a
path and names the attribute decides it: ``attr`` or ``attr=<value>`` sets
it (any value but ``false``), ``-attr`` and ``attr=false`` unset it, and
``!attr`` makes it unspecified again.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

GENERATED_ATTRIBUTE = "linguist-generated"
# Largest .gitattributes file read from the default branch.
MAX_GITATTRIBUTES_BYTES = 64 * 1024

_C_ESCAPES = {"a": "\a", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v"}


@dataclass(frozen=True)
class AttributeRule:
    """One line's pattern and what it does to the attribute (``None``: unspecified)."""

    pattern: str
    regex: re.Pattern[str]
    state: bool | None


def unquote_c(text: str) -> tuple[str, str] | None:
    """A C-quoted string at the start of *text* (as git quotes a pattern or
    a file name) and the rest, or ``None`` if unclosed.

    Octal escapes are bytes, as git writes a UTF-8 name (``\\303\\251`` is ``é``).
    """
    out = bytearray()
    i = 1
    while i < len(text):
        ch = text[i]
        if ch == '"':
            return out.decode("utf-8", errors="replace"), text[i + 1:]
        if ch == "\\" and i + 1 < len(text):
            nxt = text[i + 1]
            octal = text[i + 1:i + 4]
            if re.fullmatch(r"[0-7]{3}", octal) and int(octal, 8) < 256:
                out.append(int(octal, 8))
                i += 4
                continue
            out += _C_ESCAPES.get(nxt, nxt).encode("utf-8")
            i += 2
            continue
        out += ch.encode("utf-8")
        i += 1
    return None


def _char_class(body: str, start: int) -> tuple[str, int] | None:
    """The regex for the ``[...]`` at *start* of *body* and the index after it."""
    j = start + 1
    negate = j < len(body) and body[j] in "!^"
    if negate:
        j += 1
    first = j
    while j < len(body) and (body[j] != "]" or j == first):
        j += 1
    if j >= len(body):
        return None
    members = "".join("\\" + ch if ch in "\\^[]" else ch for ch in body[first:j])
    return f"(?!/)[{'^' if negate else ''}{members}]", j + 1


def compile_pattern(pattern: str) -> re.Pattern[str] | None:
    """A regex that fully matches the file paths *pattern* names, or ``None`` for none."""
    if not pattern or pattern.endswith("/"):
        return None
    anchored = "/" in pattern
    body = pattern[1:] if pattern.startswith("/") else pattern
    out: list[str] = []
    i = 0
    n = len(body)
    while i < n:
        if (
            body.startswith("**", i) and (i == 0 or body[i - 1] == "/")
            and (i + 2 == n or body[i + 2] == "/")
        ):
            if i + 2 == n:
                out.append(".*")
                i += 2
            else:
                out.append("(?:.*/)?")
                i += 3
            continue
        ch = body[i]
        if ch == "*":
            while i < n and body[i] == "*":
                i += 1
            out.append("[^/]*")
        elif ch == "?":
            out.append("[^/]")
            i += 1
        elif ch == "[":
            parsed = _char_class(body, i)
            if parsed is None:
                out.append(re.escape(ch))
                i += 1
            else:
                out.append(parsed[0])
                i = parsed[1]
        elif ch == "\\" and i + 1 < n:
            out.append(re.escape(body[i + 1]))
            i += 2
        else:
            out.append(re.escape(ch))
            i += 1
    prefix = "" if anchored else "(?:.*/)?"
    try:
        return re.compile(prefix + "".join(out), re.DOTALL)
    except re.error:
        return None


def _state(tokens: list[str], attribute: str) -> tuple[bool, bool | None]:
    """Whether *tokens* name *attribute*, and the state the last one gives it."""
    found = False
    state: bool | None = None
    for token in tokens:
        if token == attribute:
            found, state = True, True
        elif token == "-" + attribute:
            found, state = True, False
        elif token == "!" + attribute:
            found, state = True, None
        elif token.startswith(attribute + "="):
            found, state = True, token[len(attribute) + 1:] != "false"
    return found, state


@dataclass(frozen=True)
class GitAttributes:
    """The rules of one ``.gitattributes`` file for one attribute."""

    attribute: str
    rules: tuple[AttributeRule, ...]
    digest: str

    @classmethod
    def parse(cls, text: str, attribute: str = GENERATED_ATTRIBUTE) -> GitAttributes:
        """The lines of *text* that name *attribute*, in order."""
        rules: list[AttributeRule] = []
        for raw in text.splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith('"'):
                unquoted = unquote_c(line)
                if unquoted is None:
                    continue
                pattern, rest = unquoted
            else:
                pattern, *tail = re.split(r"\s+", line, maxsplit=1)
                rest = tail[0] if tail else ""
            if pattern.startswith(("!", "[attr]")):
                continue
            found, state = _state(rest.split(), attribute)
            if not found:
                continue
            regex = compile_pattern(pattern)
            if regex is not None:
                rules.append(AttributeRule(pattern, regex, state))
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        return cls(attribute, tuple(rules), digest)

    def is_set(self, path: str) -> bool:
        """Whether the attribute is set for *path* (a repository path without a leading ``/``)."""
        state: bool | None = None
        for rule in self.rules:
            if rule.regex.fullmatch(path):
                state = rule.state
        return state is True
