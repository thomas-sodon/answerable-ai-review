"""Where the settings file comes from, and reading it from the default branch.

In the GitHub Action the working directory is the pull request's checkout,
which its author controls, so the action reads ``answerable.toml`` through
the API from the repository's default branch instead.  The branch is
resolved to one commit first (:meth:`GitHubClient.get_default_branch_sha`)
and every trusted file is read at that commit.  Never the PR's head or its
base branch: either can be changed by the pull request or by a push that
races it.
"""

from __future__ import annotations

import logging
import re
import tomllib
from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Any, Protocol

from answerable.github import BranchHead
from answerable.settings import values_from_file
from answerable.shard import chunk_paths, split_file_chunks

logger = logging.getLogger("answerable")

# The largest settings file read from the default branch.
MAX_CONFIG_BYTES = 64 * 1024


class ConfigHost(Protocol):
    """The two reads a default-branch config fetch needs."""

    def get_default_branch_sha(self) -> BranchHead: ...

    def get_file_text(self, path: str, sha: str, *, max_bytes: int = ...) -> str | None: ...


@dataclass
class ConfigLoad:
    """What the settings-file layer came from, and what in it was not used.

    ``source`` is ``"none"`` (no file), ``"local"`` (a file on this machine)
    or ``"default-branch"``.  ``ignored`` lists ``"key (reason)"`` for every
    setting left out of a file or the environment; the CLI reports them in one
    warning.  ``deprecated`` lists ``"key (hint)"`` for every legacy key read
    in a form only earlier versions took, for another warning.
    ``parse_error`` is set when the default branch's file does not parse; the
    run then continues with no file layer.
    """

    source: str = "none"
    path: str | None = None
    branch: str | None = None
    sha: str | None = None
    found: bool = False
    parse_error: str | None = None
    ignored: list[str] = field(default_factory=list)
    deprecated: list[str] = field(default_factory=list)


def toml_error_line(exc: tomllib.TOMLDecodeError) -> int | None:
    """The line a TOML parse error points at, if it says."""
    lineno = getattr(exc, "lineno", None)
    if isinstance(lineno, int):
        return lineno
    match = re.search(r"\(at line (\d+)", str(exc))
    return int(match.group(1)) if match else None


def load_default_branch_config(host: ConfigHost, path: str, load: ConfigLoad) -> dict[str, Any]:
    """Return the ``[review]`` settings of *path* on the default branch.

    Fills *load* as it goes.  A missing file (404) means no settings.  A file
    that does not parse sets ``load.parse_error`` and gives no settings.
    Every other failure (the branch or commit cannot be read, the path is
    not a plain file, it is over :data:`MAX_CONFIG_BYTES` or not UTF-8 base64)
    raises :class:`~answerable.github.GitHubError`, so the run fails closed
    rather than run with settings looser than the ones configured.
    """
    load.source = "default-branch"
    load.path = path
    head = host.get_default_branch_sha()
    load.branch, load.sha = head.name, head.sha
    text = host.get_file_text(path, head.sha, max_bytes=MAX_CONFIG_BYTES)
    if text is None:
        logger.info("No %s on the default branch (commit %s); using no settings file", path, head.sha[:12])
        return {}
    load.found = True
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        line = toml_error_line(exc)
        load.parse_error = f"line {line}" if line else "unknown line"
        return {}
    section = data.get("review")
    if section is None:
        logger.info("%s on the default branch has no [review] table", path)
        return {}
    if not isinstance(section, dict):
        load.ignored.append("review (not a table)")
        return {}
    values = values_from_file(section, ignored=load.ignored, deprecated=load.deprecated)
    logger.info(
        "Settings file: %s on the default branch (commit %s), %d setting(s)",
        path, head.sha[:12], len(values),
    )
    return values


# ---------------------------------------------------------------------------
# Pull requests that change a trusted file
# ---------------------------------------------------------------------------

def diff_paths(diff: str) -> set[str]:
    """Every path a git diff adds, changes, deletes, renames or copies (old and new).

    Read file by file from each file's header lines
    (:func:`~answerable.shard.file_paths`), so a file with no hunks (a
    binary, empty or mode-only change) counts, a line inside a hunk never
    does, and names are read as git writes them: decoded when quoted, and
    without the tab git puts after a name with a space.
    """
    return {path for chunk in split_file_chunks(diff) for path in chunk_paths(chunk)}


def changed_trusted_files(
    diff: str | None, trusted: list[str], *, listed: Collection[str] = (),
) -> list[str]:
    """The *trusted* paths that *diff* touches or *listed* names, in *trusted* order.

    A trusted file is read from the default branch, so a pull request that
    changes it changes nothing until it is merged.  *listed* is every path
    the list of changed files named when GitHub refused the diff
    (:attr:`~answerable.diffsource.FilesDiff.paths`): a file that list gives
    no patch for is not in *diff*, but still changed.
    """
    if not trusted or not (diff or listed):
        return []
    touched = diff_paths(diff or "") | set(listed)
    return [path for path in trusted if path in touched]
