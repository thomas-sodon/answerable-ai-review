"""Where the opt-in exports go: the findings file, the SARIF file and session transcripts.

Each path comes from a flag or the environment only, never from a settings
file (rule S2).  Each must lead outside the working directory and every
context directory (rule S6): the sessions read those, so a later session
could read an export, and the working directory is the pull request's
checkout, where a symlink could send a write anywhere.  :func:`export_targets`
checks every path where it really leads (symlinks resolved) before any
session starts; the CLI ends the run on the first that fails (fail closed).

:func:`write_export` writes a file without following a symlink at its last
part.  A failure to write is logged and never changes the run's result, as
for the run record.
"""

from __future__ import annotations

import logging
import os
import stat
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from answerable.settings import Settings

logger = logging.getLogger("answerable")

# The export settings, and what each writes (for messages).
EXPORT_SETTINGS: dict[str, str] = {
    "findings_file": "findings-file",
    "sarif_file": "sarif-file",
    "debug_transcript_dir": "debug-transcript-dir",
}


class ExportPathError(ValueError):
    """An export path that may not be written; the message names it and says why."""


def _within(path: Path, base: Path) -> bool:
    return path == base or path.is_relative_to(base)


def check_export_path(
    value: str, *, name: str, cwd: Path, readable: Iterable[Path] = (), directory: bool = False,
) -> Path:
    """Where the export setting *name* = *value* really leads, or :class:`ExportPathError`.

    *value* must be absolute.  Its real path (every symlink in it resolved)
    may not be *cwd* or inside it, nor inside any of the *readable*
    directories, which the sessions may read.  When it exists it must be a
    regular file, or with *directory* a directory.
    """
    flag = EXPORT_SETTINGS.get(name, name)
    if not value or not os.path.isabs(value):
        raise ExportPathError(f"{flag} is not an absolute path")
    real = Path(os.path.realpath(value))
    bases = [Path(os.path.abspath(cwd)), Path(os.path.realpath(cwd))]
    bases += [Path(os.path.realpath(d)) for d in readable]
    for base in bases:
        if _within(real, base):
            raise ExportPathError(
                f"{flag} leads into the working directory or a context directory, which the "
                "model can read; give a path outside them, such as under $RUNNER_TEMP",
            )
    try:
        mode = os.stat(real).st_mode
    except FileNotFoundError:
        return real
    except OSError as exc:
        raise ExportPathError(f"{flag} cannot be checked: {exc.strerror or type(exc).__name__}") from None
    if directory and not stat.S_ISDIR(mode):
        raise ExportPathError(f"{flag} is not a directory")
    if not directory and not stat.S_ISREG(mode):
        raise ExportPathError(f"{flag} is not a regular file")
    return real


@dataclass(frozen=True)
class ExportTargets:
    """The checked export paths of a run; ``None`` where the setting is empty.

    *cwd* and *readable* are what the paths were checked against, so
    :meth:`write` can check a path again just before it writes.
    """

    findings_file: Path | None = None
    sarif_file: Path | None = None
    transcript_dir: Path | None = None
    cwd: Path | None = None
    readable: tuple[Path, ...] = ()

    @property
    def wants_findings(self) -> bool:
        """Whether the run records what became of each finding (findings or SARIF file)."""
        return self.findings_file is not None or self.sarif_file is not None

    @property
    def any(self) -> bool:
        return self.wants_findings or self.transcript_dir is not None

    def write(self, name: str, text: str, *, log: logging.Logger | None = None) -> Path | None:
        """Write *text* to the export file *name* (``findings_file`` or
        ``sarif_file``); the path written, or ``None``.

        The path is checked again first (:func:`check_export_path`); a path
        that fails now, like a failed write, is logged and not written.
        """
        path = getattr(self, name, None) if name in ("findings_file", "sarif_file") else None
        if not isinstance(path, Path):
            return None
        what = EXPORT_SETTINGS[name]
        if self.cwd is not None:
            try:
                path = check_export_path(str(path), name=name, cwd=self.cwd, readable=self.readable)
            except ExportPathError as exc:
                (log or logger).warning("The %s was not written: %s", what, exc)
                return None
        return path if write_export(path, text, what=what, log=log) else None


def export_targets(
    settings: Settings, *, cwd: Path, readable: Iterable[Path] = (), reserved: Iterable[Path] = (),
) -> ExportTargets:
    """The run's export paths, each checked (:func:`check_export_path`).

    Raises :class:`ExportPathError` for the first that may not be written,
    when the findings file and the SARIF file are the same file, and when
    either is one of the *reserved* files (the run record).
    """
    dirs = tuple(readable)
    found: dict[str, Path] = {}
    for name in EXPORT_SETTINGS:
        value = settings.get_str(name)
        if value:
            found[name] = check_export_path(
                value, name=name, cwd=cwd, readable=dirs, directory=name == "debug_transcript_dir",
            )
    if "findings_file" in found and found.get("findings_file") == found.get("sarif_file"):
        raise ExportPathError("findings-file and sarif-file lead to the same file")
    taken = {Path(os.path.realpath(path)) for path in reserved}
    for name in ("findings_file", "sarif_file"):
        if found.get(name) in taken:
            raise ExportPathError(f"{EXPORT_SETTINGS[name]} leads to the run record")
    return ExportTargets(
        findings_file=found.get("findings_file"),
        sarif_file=found.get("sarif_file"),
        transcript_dir=found.get("debug_transcript_dir"),
        cwd=cwd,
        readable=dirs,
    )


def open_private(path: Path, *, mode: int = 0o600, exclusive: bool = False) -> int:
    """A file descriptor for writing *path*, made if missing; never through a
    symlink at its last part.  Its directory is made (``0o700``) if missing.

    With *exclusive*, a file that exists already is an error (``FileExistsError``).
    """
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    flags |= os.O_EXCL if exclusive else os.O_TRUNC
    return os.open(path, flags, mode)


def write_export(path: Path, text: str, *, what: str, log: logging.Logger | None = None) -> bool:
    """Write *text* to *path* (``0o644``); returns whether it was written.

    A failure is logged as a warning naming *what*, never raised.
    """
    try:
        fd = open_private(path, mode=0o644)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
    except Exception as exc:
        reason = getattr(exc, "strerror", None) or type(exc).__name__
        (log or logger).warning("Could not write the %s: %s", what, reason)
        return False
    return True
