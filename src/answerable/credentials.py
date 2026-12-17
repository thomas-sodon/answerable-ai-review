"""Credentials the model could read: refuse to start a session next to them.

Claude Code lets a session read any file inside its working directory (and
any added directory).  In the GitHub Action that is the pull request's
checkout, and some setups leave credentials there:

- ``actions/checkout`` with ``persist-credentials: true`` (its default)
  writes the job's token into ``.git/config`` as an ``http.<url>.extraheader``
  ``AUTHORIZATION`` header, also in each submodule's config;
- ``google-github-actions/auth`` writes ``gha-creds-<hash>.json`` into the
  workspace by default;
- ``GOOGLE_APPLICATION_CREDENTIALS``, ``AWS_SHARED_CREDENTIALS_FILE`` and
  similar variables can point at a file inside it.

:func:`find_exposed_credentials` finds these without reading out anything
but whether they are there; the CLI refuses to start a session when it finds
any (``allow_credentials_in_checkout`` overrides that, unsafely).
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

logger = logging.getLogger("answerable")

# Variables that name a credential file.
CREDENTIAL_FILE_VARS: Final = (
    "GOOGLE_APPLICATION_CREDENTIALS",
    "GOOGLE_GHA_CREDS_PATH",
    "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE",
    "AWS_SHARED_CREDENTIALS_FILE",
    "AWS_WEB_IDENTITY_TOKEN_FILE",
)

# Git config lines that hold a credential: an Authorization header, or a
# remote URL with a password in it.  Git keys are case-insensitive.
_EXTRAHEADER_RE = re.compile(r'\bextraheader\s*=\s*"?\s*authorization\s*:', re.IGNORECASE)
_URL_PASSWORD_RE = re.compile(
    r"^\s*(?:push)?url\s*=\s*\"?[a-z][a-z0-9+.-]*://[^/\s@:]+:[^/\s@]+@", re.IGNORECASE | re.MULTILINE,
)
# ``path`` values: ``include.path`` and ``includeIf.<cond>.path`` load
# another config file (actions/checkout v6 keeps its token in one).
_INCLUDE_PATH_RE = re.compile(r'^\s*path\s*=\s*"?([^"\n]+?)"?\s*$', re.IGNORECASE | re.MULTILINE)
# Included config files followed from one repository.
_MAX_INCLUDES: Final = 50
# Read no more of a git config file than this.
_MAX_CONFIG_BYTES: Final = 1024 * 1024
# Submodule configs looked at under .git/modules.
_MAX_MODULE_CONFIGS: Final = 200


@dataclass(frozen=True)
class Exposure:
    """A credential the model could read: what it is, and where (relative)."""

    what: str
    where: str

    def __str__(self) -> str:
        return f"{self.where}: {self.what}"


def _real(path: Path) -> Path:
    return Path(os.path.realpath(path))


def _absolute(path: Path) -> Path:
    """*path* made absolute without following symlinks."""
    return Path(os.path.abspath(path))


@dataclass(frozen=True)
class _Root:
    """A directory the session can read, as given and with symlinks resolved."""

    given: Path
    real: Path


def _where(path: Path, roots: Sequence[_Root]) -> str | None:
    """*path* relative to the root it lies in, or ``None`` when it is in none.

    A path counts as inside when either its own location or the file a
    symlink leads to is: whether a session may follow the link is up to
    Claude Code, so both fail closed.
    """
    candidates = (_absolute(path), _real(path))
    for root in roots:
        for candidate in candidates:
            for base in (root.given, root.real):
                if candidate == base or candidate.is_relative_to(base):
                    return candidate.relative_to(base).as_posix() or "."
    return None


def _git_dir(root: Path) -> Path | None:
    """The git directory of the repository whose top is *root*, if any.

    ``.git`` is a directory, or a file ``gitdir: <path>`` (worktrees and
    submodules).
    """
    dot_git = root / ".git"
    if dot_git.is_dir():
        return dot_git
    if dot_git.is_file():
        try:
            first = dot_git.read_text(encoding="utf-8", errors="replace")[:4096].splitlines()[:1]
        except OSError:
            return None
        if first and first[0].startswith("gitdir:"):
            target = Path(first[0][len("gitdir:"):].strip())
            return target if target.is_absolute() else root / target
    return None


def _git_configs(git_dir: Path) -> Iterator[Path]:
    """The config files of *git_dir*: its own, its worktrees' and its submodules'."""
    for name in ("config", "config.worktree"):
        yield git_dir / name
    common = git_dir / "commondir"
    if common.is_file():
        try:
            target = Path(common.read_text(encoding="utf-8", errors="replace").strip())
        except OSError:
            target = Path()
        if target != Path():
            yield (target if target.is_absolute() else git_dir / target) / "config"
    yield from sorted((git_dir / "worktrees").glob("*/config.worktree"))
    modules = git_dir / "modules"
    if modules.is_dir():
        found = 0
        for path in sorted(modules.rglob("config")):
            if found >= _MAX_MODULE_CONFIGS:
                break
            if path.is_file():
                found += 1
                yield path


def _read_config(path: Path) -> str | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read(_MAX_CONFIG_BYTES)
    except OSError:
        # Unreadable here means unreadable to the session too.
        logger.debug("Could not read %s", path, exc_info=True)
        return None


def _includes(path: Path, text: str) -> Iterator[Path]:
    """The files *text* (the config file at *path*) may include."""
    for match in _INCLUDE_PATH_RE.finditer(text):
        value = match.group(1).strip()
        if not value:
            continue
        target = Path(os.path.expanduser(value))
        yield target if target.is_absolute() else path.parent / target


def _git_config_exposures(root: _Root, roots: Sequence[_Root]) -> list[Exposure]:
    git_dir = _git_dir(root.given)
    if git_dir is None:
        return []
    found: list[Exposure] = []
    seen: set[Path] = set()
    pending = list(_git_configs(git_dir))
    included = 0
    while pending:
        path = pending.pop(0)
        real = _real(path)
        if real in seen or not real.is_file():
            continue
        seen.add(real)
        text = _read_config(real)
        if text is None:
            continue
        for target in _includes(path, text):
            if included < _MAX_INCLUDES:
                included += 1
                pending.append(target)
        where = _where(path, roots)
        if where is None:
            continue  # outside every root: the session cannot read it
        if _EXTRAHEADER_RE.search(text):
            found.append(Exposure("an http extraheader with an Authorization header", where))
        if _URL_PASSWORD_RE.search(text):
            found.append(Exposure("a remote URL with a password in it", where))
    return found


def find_exposed_credentials(
    roots: Sequence[Path | str],
    environ: Mapping[str, str] | None = None,
) -> list[Exposure]:
    """Credentials readable inside any of *roots* (the session's working
    directory first, then any added directories).

    Looks at each root's git config files (``.git/config``, worktree and
    submodule configs, and the files they include that lie inside a root),
    ``gha-creds-*.json`` at each root's top, and the files that
    :data:`CREDENTIAL_FILE_VARS` in *environ* name.  Only paths
    and fixed descriptions come back, never content.
    """
    env = os.environ if environ is None else environ
    resolved = [_Root(_absolute(Path(root)), _real(Path(root))) for root in roots]
    found: list[Exposure] = []
    for root in resolved:
        found += _git_config_exposures(root, resolved)
        for path in sorted(root.given.glob("gha-creds-*.json")):
            if path.is_file():
                found.append(Exposure("a google-github-actions/auth credentials file", path.name))
    for name in CREDENTIAL_FILE_VARS:
        value = env.get(name, "").strip()
        if not value:
            continue
        path = Path(value)
        where = _where(path, resolved)
        if where is not None and _real(path).is_file():
            found.append(Exposure(f"the file {name} names", where))
    unique: list[Exposure] = []
    for exposure in found:
        if exposure not in unique:
            unique.append(exposure)
    return unique
