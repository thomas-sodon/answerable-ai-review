"""Credentials the model could read: refuse to start a session next to them.

Claude Code lets a session read any file inside its working directory (and
any added directory).  In the GitHub Action that is the pull request's
checkout, and some setups leave credentials there:

- ``actions/checkout`` with ``persist-credentials: true`` (its default)
  writes the job's token into ``.git/config`` as an ``http.<url>.extraheader``
  ``AUTHORIZATION`` header, also in each submodule's config, and in the
  ``.git/config`` of any other checkout it makes inside the directory
  (``path:``);
- a git config can hold a URL with a token in it: a remote cloned as
  ``https://$TOKEN@github.com/...``, or a ``url.<url>.insteadOf`` rule;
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
from urllib.parse import unquote

from answerable.sanitize import has_token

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
# Any other URL with credentials, anywhere in the file: a ``[url "..."]``
# section name, an ``insteadOf`` value, a proxy.  A URL of any scheme counts
# with a password; an http(s) or ftp(s) URL also with a user name that looks
# like a token (:func:`_token_like_user`), as GitHub takes a token as one
# (what ``git clone https://$TOKEN@github.com/...`` writes).  So
# ``ssh://git@host/...`` does not, nor a plain user name such as the one
# Bitbucket and Azure DevOps put in their clone URLs.
_URL_PASSWORD_ANY_RE = re.compile(r'\b[a-z][a-z0-9+.-]*://[^/\s@:"]+:[^/\s@"]+@', re.IGNORECASE)
# An http(s) or ftp(s) URL with user info: the user info (up to the last
# ``@`` before the host), the host, and the first path segment.
_URL_USER_RE = re.compile(
    r'\b(?:https?|ftps?)://([^/\s"]+)@([^/\s"@]*)(?:/([^/\s"?#]*))?', re.IGNORECASE,
)
# A user name this long counts as a token: every common token format is.
_TOKEN_USER_MIN_CHARS: Final = 20
# ``path`` values: ``include.path`` and ``includeIf.<cond>.path`` load
# another config file (actions/checkout v6 keeps its token in one).
_INCLUDE_PATH_RE = re.compile(r'^\s*path\s*=\s*"?([^"\n]+?)"?\s*$', re.IGNORECASE | re.MULTILINE)
# Included config files followed from one repository.
_MAX_INCLUDES: Final = 50
# Read no more of a git config file than this.
_MAX_CONFIG_BYTES: Final = 1024 * 1024
# Submodule configs looked at under .git/modules.
_MAX_MODULE_CONFIGS: Final = 200
# How many directory levels below a root are searched for other git checkouts.
MAX_CHECKOUT_DEPTH: Final = 4
# Directories listed in that search, per root; past it the search fails closed.
_MAX_SEARCHED_DIRS = 50_000
TOO_MANY_DIRS: Final = "too many directories to search them all for other git checkouts' credentials"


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


def _fs_path(text: str) -> Path:
    """A path read from a git file (decoded as UTF-8 with
    ``"surrogateescape"``), as Python's file system calls take it: git's
    bytes, in any locale, a name that is not UTF-8 included."""
    return Path(os.fsdecode(text.encode("utf-8", "surrogateescape")))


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
            first = dot_git.read_text(encoding="utf-8", errors="surrogateescape")[:4096].splitlines()[:1]
        except OSError:
            return None
        if first and first[0].startswith("gitdir:"):
            target = _fs_path(first[0][len("gitdir:"):].strip())
            return target if target.is_absolute() else root / target
    return None


def _git_configs(git_dir: Path) -> Iterator[Path]:
    """The config files of *git_dir*: its own, its worktrees' and its submodules'."""
    for name in ("config", "config.worktree"):
        yield git_dir / name
    common = git_dir / "commondir"
    if common.is_file():
        try:
            target = _fs_path(common.read_text(encoding="utf-8", errors="surrogateescape").strip())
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
        # surrogateescape keeps an included path git's bytes (_includes).
        with open(path, encoding="utf-8", errors="surrogateescape") as handle:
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
        target = Path(os.path.expanduser(_fs_path(value)))
        yield target if target.is_absolute() else path.parent / target


def _checkout_tops(root: Path) -> tuple[list[Path], bool]:
    """The directories in *root*, itself included and down to
    :data:`MAX_CHECKOUT_DEPTH` levels below it, that have a ``.git`` entry;
    and whether the search stopped at :data:`_MAX_SEARCHED_DIRS` first.

    Symlinked directories are not followed (Claude Code refuses reads
    outside the working directory through one, and a link can loop), and
    ``.git`` directories are not searched: :func:`_git_configs` covers them.
    """
    tops: list[Path] = []
    base = len(root.parts)
    for listed, (dirpath, dirnames, filenames) in enumerate(os.walk(root), start=1):
        if listed > _MAX_SEARCHED_DIRS:
            return tops, True
        here = Path(dirpath)
        if ".git" in dirnames or ".git" in filenames:
            tops.append(here)
        if len(here.parts) - base >= MAX_CHECKOUT_DEPTH:
            dirnames[:] = []
        else:
            dirnames[:] = sorted(name for name in dirnames if name != ".git")
    return tops, False


def _git_config_exposures(top: Path, roots: Sequence[_Root]) -> list[Exposure]:
    """Credentials in the git config files of the repository whose top is *top*."""
    git_dir = _git_dir(top)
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
        elif _has_url_credentials(text):
            found.append(Exposure("a URL with credentials in it", where))
    return found


def _token_like_user(user_info: str, host: str, segment: str | None) -> bool:
    """Whether the user info of an http(s) or ftp(s) URL may hold a credential.

    It does with a password, or with a user name that looks like a token: one
    of :data:`_TOKEN_USER_MIN_CHARS` characters or more, or one a token
    pattern recognises (:func:`~answerable.sanitize.has_token`).  An Azure
    DevOps clone URL, ``https://ORG@dev.azure.com/ORG/...``, names the
    organization, not a token.
    """
    name, _, password = user_info.partition(":")
    if password:
        return True
    decoded = unquote(name)
    if not (max(len(name), len(decoded)) >= _TOKEN_USER_MIN_CHARS or has_token(decoded)):
        return False
    azure_org = (
        host.partition(":")[0].lower() == "dev.azure.com"
        and segment is not None
        and decoded.lower() == unquote(segment).lower()
    )
    return not azure_org


def _has_url_credentials(text: str) -> bool:
    """Whether a URL anywhere in git config *text* holds credentials
    (:data:`_URL_PASSWORD_ANY_RE`, :func:`_token_like_user`)."""
    if _URL_PASSWORD_ANY_RE.search(text):
        return True
    return any(
        _token_like_user(m.group(1), m.group(2), m.group(3)) for m in _URL_USER_RE.finditer(text)
    )


def find_exposed_credentials(
    roots: Sequence[Path | str],
    environ: Mapping[str, str] | None = None,
) -> list[Exposure]:
    """Credentials readable inside any of *roots* (the session's working
    directory first, then any added directories).

    Looks at the git config files (``.git/config``, worktree and submodule
    configs, and the files they include that lie inside a root) of each
    root's repository and of every other checkout inside a root, down to
    :data:`MAX_CHECKOUT_DEPTH` levels; ``gha-creds-*.json`` at each root's
    top; and the files that :data:`CREDENTIAL_FILE_VARS` in *environ* name.
    A root with too many directories to search fails closed
    (:data:`TOO_MANY_DIRS`).  Only paths and fixed descriptions come back,
    never content.
    """
    env = os.environ if environ is None else environ
    resolved = [_Root(_absolute(Path(root)), _real(Path(root))) for root in roots]
    found: list[Exposure] = []
    for root in resolved:
        tops, cut_short = _checkout_tops(root.given)
        for top in tops:
            found += _git_config_exposures(top, resolved)
        if cut_short:
            found.append(Exposure(TOO_MANY_DIRS, "."))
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
