"""Each Claude session's messages as one JSONL file, for debugging (``debug_transcript_dir``).

Opt-in.  :class:`TranscriptLog` names one file per session attempt in a
directory the CLI checked (:mod:`answerable.exports`): outside the working
directory and every context directory, so no session can read another's
transcript.  Each file is made new (never through a symlink, never over an
existing file), with mode ``0o600``.

A file's first line is ``{"type": "start", ...}`` with the session's kind,
attempt, options, system prompt and prompt; then one ``{"type": "message"}``
line per message the SDK streamed, as its dataclass fields; then
``{"type": "end"}`` with how it ended (an error's class name only, or
``"interrupted"``).  Every
string is scrubbed of credentials (:func:`~answerable.sanitize.scrub_secrets`),
but the files still hold the prompts, the pull request's text and diff, and
every file the model read.  Files stop growing at :data:`MAX_FILE_BYTES`, and
the run's at :data:`MAX_RUN_BYTES`.

Writing never fails a session: the first error is logged, and the run writes
no more transcripts.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import math
import os
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from answerable.exports import open_private
from answerable.sanitize import scrub_secrets

logger = logging.getLogger("answerable")

MAX_FILE_BYTES = 32 * 1024 * 1024
MAX_RUN_BYTES = 256 * 1024 * 1024
# Characters of one string kept; the rest is replaced by a note of its length.
MAX_STRING_CHARS = 200_000
_MAX_DEPTH = 24
_MAX_ITEMS = 5_000

_LABEL_RE = re.compile(r"[a-z][a-z-]{0,19}")
# A UTF-16 half on its own, as json.loads makes of an escape like "\ud83d"
# (a tool result cut inside an emoji): it cannot be written as UTF-8.
_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")


def _clean(text: str) -> str:
    """*text* scrubbed of credentials, each lone surrogate as U+FFFD."""
    return _SURROGATE_RE.sub("\ufffd", scrub_secrets(text))


def scrubbed(value: object, depth: int = 0) -> Any:
    """*value* as JSON data, every string scrubbed of credentials.

    Dataclasses (the SDK's messages and blocks) become objects with a
    ``_type``; anything else unknown becomes its scrubbed ``repr``.  A
    lone surrogate in a string becomes U+FFFD, so every value can be written.
    """
    if depth > _MAX_DEPTH:
        return "[too deep]"
    if value is None or isinstance(value, bool | int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, str):
        text = _clean(value)
        if len(text) > MAX_STRING_CHARS:
            text = text[:MAX_STRING_CHARS] + f"... [{len(text)} chars]"
        return text
    if isinstance(value, bytes | bytearray):
        return f"[{len(value)} bytes]"
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        out: dict[str, Any] = {"_type": type(value).__name__}
        for item in dataclasses.fields(value):
            out[item.name] = scrubbed(getattr(value, item.name, None), depth + 1)
        return out
    if isinstance(value, Mapping):
        return {
            _clean(str(key))[:200]: scrubbed(item, depth + 1)
            for key, item in list(value.items())[:_MAX_ITEMS]
        }
    if isinstance(value, list | tuple | set | frozenset):
        return [scrubbed(item, depth + 1) for item in list(value)[:_MAX_ITEMS]]
    return scrubbed(repr(value)[:2000], depth + 1)


class SessionTranscript:
    """One session attempt's transcript file; see the module docstring."""

    def __init__(self, log: TranscriptLog, fd: int, path: Path) -> None:
        self._log = log
        self.path = path
        self._handle: Any = os.fdopen(fd, "w", encoding="utf-8")
        self._bytes = 0
        self._full = False

    def write(self, kind: str, /, **fields: Any) -> None:
        """Add one ``{"type": kind, ...}`` line; never raises."""
        if self._handle is None or self._full:
            return
        try:
            line = json.dumps({"type": kind, **scrubbed(fields)}, ensure_ascii=False) + "\n"
            size = len(line.encode("utf-8"))
            if self._bytes + size > MAX_FILE_BYTES or not self._log.reserve(size):
                self._full = True
                line = '{"type": "truncated", "reason": "size limit"}\n'
            self._handle.write(line)
            self._bytes += size
        except Exception as exc:
            self._log.failed(exc)
            self._close_quietly()

    def message(self, message: object) -> None:
        """Add one message the SDK streamed."""
        self.write("message", message=message)

    def close(self, error: str | None = None) -> None:
        """End the file: ``error`` names the exception's class that ended the session."""
        if self._handle is None:
            return
        end = {"type": "end", "outcome": "done" if error is None else "error",
               "error": _clean(error)[:100] if error is not None else None}
        try:
            self._handle.write(json.dumps(end) + "\n")
        except Exception as exc:
            self._log.failed(exc)
        self._close_quietly()

    def _close_quietly(self) -> None:
        handle, self._handle = self._handle, None
        if handle is not None:
            try:
                handle.close()
            except Exception as exc:  # pragma: no cover - a failed flush
                self._log.failed(exc)


class TranscriptLog:
    """The run's transcript directory: one new file per session attempt."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self._run = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + f"-{os.getpid()}"
        self._count = 0
        self._bytes = 0
        self._broken = False
        self.files: list[Path] = []

    def start(self, label: str) -> SessionTranscript | None:
        """A new transcript for a session of kind *label*, or ``None`` once writing failed."""
        if self._broken:
            return None
        self._count += 1
        kind = label if _LABEL_RE.fullmatch(label) else "session"
        path = self.directory / f"answerable-{self._run}-{self._count:03d}-{kind}.jsonl"
        try:
            fd = open_private(path, mode=0o600, exclusive=True)
        except Exception as exc:
            self.failed(exc)
            return None
        self.files.append(path)
        return SessionTranscript(self, fd, path)

    def reserve(self, size: int) -> bool:
        """Whether the run may write *size* more bytes; counts them if so."""
        if self._bytes + size > MAX_RUN_BYTES:
            return False
        self._bytes += size
        return True

    def failed(self, exc: BaseException) -> None:
        """Note a failed write; the run writes no more transcripts."""
        if not self._broken:
            reason = getattr(exc, "strerror", None) or type(exc).__name__
            logger.warning("Could not write a session transcript, so no more are written: %s", reason)
        self._broken = True
