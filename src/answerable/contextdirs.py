"""Directories outside the checkout that the sessions may also read (``context_paths``).

Each one is passed to Claude Code as an added directory, which every session
reads without asking, so it must be a directory the workflow chose and
nothing else: not the pull request's checkout or anything in or above it
(a symlink there could point anywhere), not the home directory, the runner's
temporary directory or a system directory, and nothing with the runner's own
credentials in it.  :func:`resolve_context_dirs` checks each one and returns
its real path; the CLI ends the run on the first that fails (fail closed),
and also looks for credentials in each (:func:`answerable.credentials.find_exposed_credentials`).
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from pathlib import Path

# Never a context directory, nor anything above one of them.
_SYSTEM_DIRS = frozenset(Path(p) for p in (
    "/", "/Applications", "/Library", "/System", "/Users", "/Volumes", "/bin", "/boot",
    "/dev", "/etc", "/home", "/lib", "/lib32", "/lib64", "/opt", "/private",
    "/private/etc", "/private/tmp", "/private/var", "/proc", "/root", "/run", "/sbin",
    "/srv", "/sys", "/tmp", "/usr", "/var",
))
# Nothing inside these either: they hold the machine's and the process's secrets.
_SECRET_TREES = frozenset(Path(p) for p in (
    "/boot", "/dev", "/etc", "/private/etc", "/private/var/run", "/proc", "/root", "/run",
    "/sys", "/var/run",
))
# Files at the top of a self-hosted runner's own directory.
_RUNNER_FILES = (".credentials", ".credentials_rsaparams", ".runner")
# Variables naming a directory that is never a context directory, nor in or above one.
_PRIVATE_DIR_VARS = ("RUNNER_TEMP",)


class ContextPathError(ValueError):
    """A context path that may not be read; the message names it and says why."""


def _real(path: Path | str) -> Path:
    return Path(os.path.realpath(path))


def _within(path: Path, base: Path) -> bool:
    return path == base or path.is_relative_to(base)


def _walk(value: str, cwd: Path, cwd_real: Path) -> Path:
    """The real path of *value*, resolved one part at a time.

    Raises :class:`ContextPathError` if any step lands in the working
    directory: what lies there, symlinks included, is the pull request's.
    """
    raw = Path(value)
    current = Path(raw.anchor) if raw.is_absolute() else cwd_real
    for part in raw.parts[1:] if raw.is_absolute() else raw.parts:
        if part in ("", "."):
            continue
        if part == "..":
            current = current.parent
            continue
        step = current / part
        if _within(step, cwd) or _within(step, cwd_real):
            raise ContextPathError(f"{value} is the working directory or inside it")
        current = _real(step)
        if _within(current, cwd) or _within(current, cwd_real):
            raise ContextPathError(f"{value} leads into the working directory")
    return current


def check_context_dir(value: str, *, cwd: Path, environ: Mapping[str, str]) -> Path:
    """The real path of the context directory *value*, or :class:`ContextPathError`.

    A relative *value* is taken from *cwd*, the directory the sessions run in.
    """
    if not value.strip():
        raise ContextPathError("a context path is empty")
    cwd_abs = Path(os.path.abspath(cwd))
    cwd_real = _real(cwd)
    real = _walk(value, cwd_abs, cwd_real)
    if not real.is_dir():
        raise ContextPathError(f"{value} is not a directory")
    for base in (cwd_abs, cwd_real):
        if _within(base, real):
            raise ContextPathError(f"{value} holds the working directory")
    for system in _SYSTEM_DIRS:
        if _within(system, real):
            raise ContextPathError(f"{value} is a system directory or above one")
    for tree in _SECRET_TREES:
        if _within(real, tree):
            raise ContextPathError(f"{value} is inside a system directory")
    home = environ.get("HOME", "").strip()
    if home:
        home_real = _real(home)
        if _within(home_real, real):
            raise ContextPathError(f"{value} is the home directory or above it")
        if real.is_relative_to(home_real) and real.relative_to(home_real).parts[0].startswith("."):
            raise ContextPathError(f"{value} is in a hidden directory of the home directory")
    for name in _PRIVATE_DIR_VARS:
        private = environ.get(name, "").strip()
        if private and (_within(real, _real(private)) or _within(_real(private), real)):
            raise ContextPathError(f"{value} is {name}, or in or above it")
    if any((real / name).exists() for name in _RUNNER_FILES):
        raise ContextPathError(f"{value} looks like a runner's own directory")
    return real


def resolve_context_dirs(
    values: Iterable[str], *, cwd: Path, environ: Mapping[str, str] | None = None,
) -> list[Path]:
    """The real path of each context directory in *values*, each once, in order.

    Raises :class:`ContextPathError` for the first that may not be read.
    """
    env = os.environ if environ is None else environ
    resolved: list[Path] = []
    for value in values:
        real = check_context_dir(value, cwd=cwd, environ=env)
        if real not in resolved:
            resolved.append(real)
    return resolved
