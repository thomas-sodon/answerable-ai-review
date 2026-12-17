"""Helpers for tests that read prompts with fenced data (rule S4)."""

from __future__ import annotations

import re

_OPEN_RE = re.compile(r"<untrusted-([0-9a-f]{16,64}) source=")


def nonce_of(prompt: str) -> str:
    """The nonce of the fences in *prompt* (the first one; all are the same)."""
    match = _OPEN_RE.search(prompt)
    assert match, "the prompt has no fenced data"
    return match.group(1)


def fenced(prompt: str) -> list[tuple[str, str]]:
    """``(source, text)`` of every fence in *prompt*, in order."""
    nonce = nonce_of(prompt)
    pattern = re.compile(
        rf'<untrusted-{nonce} source="([^"]*)">\n(.*?)\n</untrusted-{nonce}>', re.DOTALL,
    )
    return pattern.findall(prompt)


def outside(prompt: str) -> str:
    """*prompt* with every fenced block removed: the trusted text only."""
    nonce = nonce_of(prompt)
    return re.sub(
        rf"<untrusted-{nonce} source=\"[^\"]*\">\n.*?\n</untrusted-{nonce}>", "", prompt,
        flags=re.DOTALL,
    )


def first_fence(prompt: str) -> int:
    """Where the first fenced block of *prompt* starts (the rules only name the tags)."""
    nonce = nonce_of(prompt)
    match = re.search(rf'<untrusted-{nonce} source="[^"]*">\n', prompt)
    assert match, "the prompt has no fenced data"
    return match.start()
