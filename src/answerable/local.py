"""Reviewing a local diff: ``answerable --local`` (no GitHub at all).

The diff is read with ``git`` in the repository the command runs in: the
commits since the merge base of ``--base`` (default: the remote's default
branch) and ``HEAD``, or with ``--uncommitted`` the working tree, untracked
files included, against ``HEAD`` (or against that merge base when ``--base``
is given too).  Only the review and verification sessions run; there is no
dedupe, fix check or posting, and nothing is read from or written to GitHub.

Instructions, learnings and the root ``.gitattributes`` are read from the
commit ``HEAD`` points at (:class:`GitFiles`), not from the working tree.

Every ``git`` call runs without external diff drivers, text conversion, a
pager, a file system monitor, signature checks or hooks (a working-tree
diff that writes the index back would run ``post-index-change``), and
fetches nothing: a partial clone's missing objects are not fetched from its
promisor remote (that would run the upload-pack, ssh, credential or remote
helper programs its configuration names) and no transport is allowed, so
the call fails instead (:class:`MissingObjectsError`).  A diff's failure is
told apart by git's messages, read untranslated so in any locale; a file at
``HEAD`` is looked up in the commit's trees before its blob is read, so a
blob not fetched yet never reads as an absent file, whatever git's version
prints (:meth:`GitFiles.get_file_text`).  The diffs also run without the
filter drivers the repository's own configuration sets
(:func:`_filter_guard`) and without looking inside submodules.  So none of
these lets the repository's configuration make git run another program.
Filters from the user's global and system configuration, such as Git LFS,
still run.

With a filter off, git would read a file from the working tree as it is:
for git-crypt or transcrypt, the decrypted text the filter keeps out of
the repository.  So a working-tree diff leaves out every file whose
``filter`` attribute names a driver the guard turned off, as not reviewed
(``"filter"``), and sends none of its text.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from answerable.github import BranchHead
from answerable.scope import Coverage

logger = logging.getLogger(__name__)

# Bases tried, in order, when --base is not given.
DEFAULT_BASES = ("origin/HEAD", "origin/main", "origin/master", "main", "master")
# Untracked files added to an --uncommitted diff, and the largest one read.
MAX_UNTRACKED_FILES = 1000
MAX_UNTRACKED_BYTES = 1024 * 1024
# Commit subjects shown to the review as the change's description.
MAX_SUBJECTS = 50
GIT_TIMEOUT = 120

# Options that keep git from running anything the repository configures.  A
# working-tree diff can write the index back, which runs the post-index-change
# hook: no hooks directory, the repository's core.hooksPath or .git/hooks.
_GIT = (
    "git", "-c", "core.quotePath=false", "-c", "core.pager=cat", "-c", "core.fsmonitor=false",
    "-c", "log.showSignature=false", "-c", "core.hooksPath=/dev/null",
)
# A submodule's dirty files and inline diff would run git inside it, with
# its own configuration; it shows as the commit it points at.
_DIFF_OPTIONS = (
    "--no-color", "--no-ext-diff", "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/",
    "-M", "--no-relative", "--submodule=short", "--ignore-submodules=dirty",
)
# Configuration scopes that are the user's own; a filter driver set in any
# other (the repository's config, a file it includes, the worktree's) is off.
_USER_SCOPES = frozenset({"system", "global", "command"})
_REF_RE = re.compile(r"[A-Za-z0-9._/@{}^~:+-]{1,255}")
_SHA_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


class LocalError(Exception):
    """The local diff cannot be read: not a git repository, an unknown base, or git failed."""


class MissingObjectsError(LocalError):
    """git needs objects this partial clone does not have, and fetches nothing."""


class LocalFileContentError(LocalError):
    """A file :meth:`GitFiles.get_file_text` found is not usable text.

    ``reason`` says why in fixed words: ``too large`` or ``not UTF-8 text``
    (as :class:`~answerable.github.FileContentError`).
    """

    def __init__(self, message: str, *, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


def _git(
    args: Sequence[str], cwd: Path, *, ok: tuple[int, ...] = (0,), config: Sequence[str] = (),
    stdin: str | None = None, errors: str = "replace",
) -> str:
    """Run git with *args* in *cwd* and return its output (UTF-8, decoded
    with *errors*: ``"surrogateescape"`` keeps a path git gives back exact).

    *config* is more ``-c`` options, such as :func:`_filter_guard`'s; *stdin*
    is git's input.  The arguments and *stdin* go to git as UTF-8 in every
    locale, surrogates as the bytes they stand for, so a name read back
    from git with ``"surrogateescape"`` reaches it again as git's own bytes
    (Python would encode arguments in the locale's encoding).

    git's messages are untranslated (``LC_MESSAGES=C``, without the
    ``LC_ALL`` or ``LANGUAGE`` that would override it), so a missing
    object is told apart from any other failure in every locale.
    """
    env = {
        name: value for name, value in os.environ.items()
        if name not in {"GIT_EXTERNAL_DIFF", "LC_ALL", "LANGUAGE"}
    } | {
        "GIT_PAGER": "cat", "GIT_TERMINAL_PROMPT": "0", "LC_MESSAGES": "C",
        # No fetch from a partial clone's promisor remote (git 2.44 and
        # later), and no transport for any fetch on older git: an empty list
        # overrides every protocol.*.allow the repository sets.
        "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "",
    }
    try:
        proc = subprocess.run(
            [part.encode("utf-8", "surrogateescape") for part in (*_GIT, *config, *args)],
            cwd=str(cwd), capture_output=True, timeout=GIT_TIMEOUT,
            env=env, check=False,
            input=None if stdin is None else stdin.encode("utf-8", "surrogateescape"),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LocalError(f"git could not run ({type(exc).__name__})") from exc
    if proc.returncode not in ok:
        stderr = proc.stderr.decode("utf-8", "replace")
        if "promisor remote" in stderr or "lazy fetching disabled" in stderr:
            raise MissingObjectsError(
                f"git {args[0]} needs objects missing from this partial clone, and a local "
                "review fetches nothing: fetch them first (running the same git command yourself does)",
            )
        detail = stderr.strip().splitlines()
        raise LocalError(f"git {args[0]} failed: {detail[-1] if detail else proc.returncode}")
    return proc.stdout.decode("utf-8", errors)


def _fs_name(name: str) -> str:
    """*name* as git gave it (read with ``"surrogateescape"``), as Python's
    file system calls take it: the same bytes in every locale.

    Python encodes a path in the locale's encoding, so in a Latin-1 locale
    a name decoded as UTF-8 would name other bytes than git's.
    """
    return os.fsdecode(name.encode("utf-8", "surrogateescape"))


def _shown(name: str) -> str:
    """*name* as git gave it, for the log and the coverage: decoded as
    UTF-8, with U+FFFD for bytes that are not UTF-8."""
    return name.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def repo_root(cwd: Path) -> Path:
    """The top of the git working tree *cwd* is in, as git's bytes name it
    (a directory whose name is not UTF-8 too, in any locale)."""
    top = _git(["rev-parse", "--show-toplevel"], cwd, errors="surrogateescape").rstrip("\n")
    if not top:
        raise LocalError("not inside a git working tree")
    return Path(_fs_name(top))


@dataclass(frozen=True)
class _FilterGuard:
    """:func:`_filter_guard`'s ``-c`` options, and the drivers they turn off."""

    options: tuple[str, ...] = ()
    drivers: frozenset[str] = frozenset()


def _filter_guard(root: Path) -> _FilterGuard:
    """``-c`` options that turn off every filter driver the repository's own
    configuration sets (``.git/config``, the files it includes, the
    worktree's file), so a diff of the working tree runs none of them.

    A driver named in the user's global or system configuration only is
    left alone.  Every other name counts, as git's own bytes: ``""`` (which
    ``.gitattributes``' ``filter=`` names) and one that is not UTF-8 too.  A
    driver whose name ``-c`` cannot carry (it holds ``=``) raises
    :class:`LocalError`.  ``required`` is turned off too, so the other
    files' diff still runs; :func:`_filtered` names the files under the
    drivers turned off, which the working-tree diffs leave out.
    """
    out = _git(
        ["config", "--show-scope", "--includes", "--null", "--name-only", "--get-regexp", r"^filter\."],
        root, ok=(0, 1), errors="surrogateescape",
    )
    fields = out.split("\0")
    names: set[str] = set()
    for scope, key in zip(fields[0::2], fields[1::2], strict=False):
        # filter.<driver>.<variable>; filter.<variable> names no driver.
        name, dot, _ = key[len("filter."):].rpartition(".")
        if scope not in _USER_SCOPES and dot:
            names.add(name)
    options: list[str] = []
    for name in sorted(names):
        if "=" in name:
            raise LocalError("the repository's git configuration sets a filter git cannot be told to skip")
        for variable, value in (("clean", ""), ("smudge", ""), ("process", ""), ("required", "false")):
            options += ["-c", f"filter.{name}.{variable}={value}"]
    return _FilterGuard(tuple(options), frozenset(names))


def _filtered(root: Path, paths: Sequence[str], guard: _FilterGuard) -> set[str]:
    """Those of *paths* whose ``filter`` attribute names a driver *guard*
    turned off (``git check-attr``, which runs no program).

    A driver named ``set``, ``unset`` or ``unspecified`` reads like a
    boolean attribute, so the paths that have that one are left out too.
    The paths come back as given, bytes that are not UTF-8 included.
    """
    if not guard.drivers or not paths:
        return set()
    out = _git(
        ["check-attr", "-z", "--stdin", "filter"], root, stdin="".join(f"{path}\0" for path in paths),
        errors="surrogateescape",
    )
    fields = out.split("\0")
    return {
        path for path, value in zip(fields[0::3], fields[2::3], strict=False) if value in guard.drivers
    }


def _worktree_diff(root: Path, tree: str, guard: _FilterGuard) -> tuple[str, list[tuple[str, str]]]:
    """The diff of the working tree against *tree*, with the untracked
    files (:func:`_untracked`), and the files left out: ``(path,
    "filter")`` for a changed file under a filter *guard* turned off
    (:func:`_filtered`), then :func:`_untracked`'s."""
    held: list[str] = []
    if guard.drivers:
        # The names stay exact (a name that is not UTF-8 too), so the
        # pathspecs below leave out the very files.
        changed = _git(
            ["diff", *_DIFF_OPTIONS, "--no-renames", "--name-only", "-z", tree, "--"], root,
            config=guard.options, errors="surrogateescape",
        ).split("\0")
        held = sorted(_filtered(root, [path for path in changed if path], guard))
    shown = [_shown(path) for path in held]
    for path in shown:
        logger.warning(
            "%s is under a filter driver the repository's git configuration sets, which a "
            "local review does not run; not reviewed", path,
        )
    text = _git(
        ["diff", *_DIFF_OPTIONS, tree, "--", *(f":(top,literal,exclude){path}" for path in held)],
        root, config=guard.options,
    )
    untracked, omitted = _untracked(root, guard)
    return text + untracked, [(path, "filter") for path in shown] + omitted


def _commit(root: Path, ref: str) -> str | None:
    """The commit *ref* names, or ``None``."""
    if not _REF_RE.fullmatch(ref) or ref.startswith("-"):
        return None
    try:
        sha = _git(
            ["rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}"], root,
        ).strip()
    except MissingObjectsError:
        raise
    except LocalError:
        return None
    return sha if _SHA_RE.fullmatch(sha) else None


@dataclass(frozen=True)
class LocalDiff:
    """A local diff: its text, what it compares (for the log and the JSON
    output), the commit ``HEAD`` points at, the commit subjects since the
    merge base, and the files it could not hold."""

    text: str
    base: str
    merge_base: str | None
    head: str
    uncommitted: bool
    subjects: tuple[str, ...] = ()
    # Files left out of ``text``: ``(path, "filter")`` for a file under a
    # filter driver the repository configures, and untracked files
    # ``(path, "filter" | "size" | "max-files" | "no-diff")``.
    omitted: tuple[tuple[str, str], ...] = ()

    @property
    def coverage(self) -> Coverage:
        """What reading the diff left out, for the review's coverage."""
        return Coverage(files=len(self.omitted), omitted=list(self.omitted))

    @property
    def title(self) -> str:
        return "Uncommitted local changes" if self.uncommitted else f"Local changes since {self.base}"


def _merge_base(root: Path, base: str | None) -> tuple[str, str]:
    """``(base name, merge base)`` of *base* (or the first of :data:`DEFAULT_BASES`) and HEAD."""
    names = [base] if base is not None else list(DEFAULT_BASES)
    for name in names:
        sha = _commit(root, name)
        if sha is None:
            continue
        found = _git(["merge-base", sha, "HEAD"], root).strip()
        if not _SHA_RE.fullmatch(found):
            raise LocalError(f"{name} and HEAD have no merge base")
        return name, found
    if base is not None:
        raise LocalError(f"{base} is not a commit in this repository")
    raise LocalError(
        "no base branch found (tried " + ", ".join(DEFAULT_BASES) + "); pass --base",
    )


def _untracked_file_diff(root: Path, name: str, guard: _FilterGuard) -> str:
    """The diff that adds the untracked file *name*, or ``""`` when git ran
    and gave none: git exits 1 for a diff, and 128 (``fatal: cannot hash``)
    for a file it cannot read, such as one its mode leaves unreadable.

    git that could not run at all (:func:`_git` chains the ``OSError`` or
    timeout), and objects missing from a partial clone, still raise."""
    try:
        return _git(
            ["diff", *_DIFF_OPTIONS, "--no-index", "--", "/dev/null", name], root,
            ok=(0, 1), config=guard.options,
        )
    except MissingObjectsError:
        raise
    except LocalError as exc:
        if exc.__cause__ is not None:
            raise
        logger.debug("git gave no diff of the untracked %s: %s", _shown(name), exc)
        return ""


def _untracked(
    root: Path, guard: _FilterGuard = _FilterGuard(),
) -> tuple[str, list[tuple[str, str]]]:
    """Diffs that add each untracked, not ignored file (at most
    :data:`MAX_UNTRACKED_FILES`, each at most :data:`MAX_UNTRACKED_BYTES`),
    and the files left out: ``(path, "filter")`` for one under a filter
    *guard* turned off (:func:`_filtered`), ``(path, "size")`` for one too
    large, ``(path, "max-files")`` for those past the first files, and
    ``(path, "no-diff")`` for one git gives no diff of: a directory (a
    nested repository, a symlink to a directory) or a file that cannot be
    read.

    The names stay git's bytes for git and for the file Python examines
    (:func:`_fs_name`), in any locale; the log and the files left out show
    them as :func:`_shown` does."""
    names = sorted(
        n for n in _git(
            ["ls-files", "--others", "--exclude-standard", "-z"], root, errors="surrogateescape",
        ).split("\0") if n
    )
    if len(names) > MAX_UNTRACKED_FILES:
        logger.warning(
            "%d untracked files; only the first %d are reviewed", len(names), MAX_UNTRACKED_FILES,
        )
    omitted: list[tuple[str, str]] = []
    parts: list[str] = []
    held = _filtered(root, names[:MAX_UNTRACKED_FILES], guard)
    for name in names[:MAX_UNTRACKED_FILES]:
        path = root / _fs_name(name)
        shown = _shown(name)
        if name in held:
            logger.warning(
                "Untracked file %s is under a filter driver the repository's git configuration "
                "sets, which a local review does not run; not reviewed", shown,
            )
            omitted.append((shown, "filter"))
            continue
        try:
            # git diffs no directory against /dev/null: it would diff a file
            # named "null" inside it, if there is one, or nothing.
            if path.is_dir():
                diff = ""
            elif not path.is_symlink() and path.stat().st_size > MAX_UNTRACKED_BYTES:
                logger.warning("Untracked file %s is larger than 1 MB; not reviewed", shown)
                omitted.append((shown, "size"))
                continue
            else:
                diff = _untracked_file_diff(root, name, guard)
        except (OSError, ValueError):
            diff = ""
        if not diff:
            logger.warning(
                "git gives no diff of the untracked %s (a directory, such as a nested "
                "repository, or a file it cannot read); not reviewed", shown,
            )
            omitted.append((shown, "no-diff"))
            continue
        parts.append(diff)
    omitted += [(_shown(name), "max-files") for name in names[MAX_UNTRACKED_FILES:]]
    return "".join(parts), omitted


def local_diff(root: Path, *, base: str | None = None, uncommitted: bool = False) -> LocalDiff:
    """The diff to review in the repository at *root* (see the module docstring)."""
    head = _commit(root, "HEAD")
    if head is None:
        raise LocalError("HEAD names no commit yet")
    omitted: list[tuple[str, str]] = []
    guard = _filter_guard(root)
    if uncommitted and base is None:
        text, omitted = _worktree_diff(root, "HEAD", guard)
        return LocalDiff(
            text=text, base="HEAD", merge_base=None, head=head, uncommitted=True,
            omitted=tuple(omitted),
        )
    name, merge_base = _merge_base(root, base)
    if uncommitted:
        text, omitted = _worktree_diff(root, merge_base, guard)
    else:
        # Two commits' blobs: git reads no file through a filter.
        text = _git(["diff", *_DIFF_OPTIONS, merge_base, head, "--"], root, config=guard.options)
    subjects = _git(
        ["log", f"--max-count={MAX_SUBJECTS}", "--format=%s", f"{merge_base}..{head}", "--"], root,
    ).splitlines()
    return LocalDiff(
        text=text, base=name, merge_base=merge_base, head=head, uncommitted=uncommitted,
        subjects=tuple(s for s in subjects if s.strip()), omitted=tuple(omitted),
    )


class GitFiles:
    """Files at a commit of the local repository, for the trusted files
    (:func:`answerable.instructions.fetch_context_files`) and ``.gitattributes``.

    *head* stands in for the default branch's commit.
    """

    def __init__(self, root: Path, head: str) -> None:
        self._root = root
        self._head = head

    def get_default_branch_sha(self) -> BranchHead:
        return BranchHead(name="HEAD", sha=self._head)

    def get_file_text(self, path: str, sha: str, *, max_bytes: int = 64 * 1024) -> str | None:
        """*path* at commit *sha*; ``None`` when it is not there.  Larger than
        *max_bytes*, or not text, raises :class:`LocalFileContentError`.

        Whether *path* is there is read from the commit's trees alone (``git
        ls-tree``), and its blob is looked up apart, so the answer does not
        hang on what git prints: an entry whose blob this repository lacks
        (a partial clone has not fetched it yet) raises
        :class:`MissingObjectsError`, and a tree git cannot read raises
        :class:`LocalError`.  Neither reads as an absent file.
        """
        if not _SHA_RE.fullmatch(sha) or path.startswith(("-", "/")) or "\0" in path:
            raise LocalError("not a commit and path")
        listing = _git(
            ["ls-tree", "-z", "--full-tree", sha, "--", f":(literal){path}"], self._root,
            errors="surrogateescape",
        )
        # "<mode> <type> <object>\t<path>": the entry named exactly *path*.
        entry = next(
            (meta.split(" ") for meta, _, name in (item.partition("\t") for item in listing.split("\0"))
             if name == path),
            None,
        )
        if entry is None or entry[1:2] != ["blob"]:
            return None
        oid = entry[-1]
        if len(entry) != 3 or not _SHA_RE.fullmatch(oid):
            raise LocalError(f"git gave no object for {path}")
        info = _git(["cat-file", "--batch-check"], self._root, stdin=f"{oid}\n").split()
        if info == [oid, "missing"]:
            raise MissingObjectsError(
                f"{path} is in commit {sha[:12]}, but its blob is missing from this partial clone, and "
                f"a local review fetches nothing: fetch it first (git show {sha[:12]}:{path} does)",
            )
        if len(info) != 3 or info[:2] != [oid, "blob"] or not info[2].isdigit():
            raise LocalError(f"git gave no size for {path}")
        if int(info[2]) > max_bytes:
            raise LocalFileContentError(f"{path} is larger than {max_bytes} bytes", reason="too large")
        text = _git(["cat-file", "blob", oid], self._root)
        if "\ufffd" in text or "\0" in text:
            raise LocalFileContentError(f"{path} is not UTF-8 text", reason="not UTF-8 text")
        return text


class LocalHost:
    """The only host a local review has: the change's title and description.

    Any other host call is a bug (a local review reads nothing from GitHub)
    and raises :class:`LocalError`.
    """

    def __init__(self, title: str, body: str = "") -> None:
        self._info = {"title": title, "body": body}

    def get_pr_info(self, pr_number: int) -> dict[str, str]:
        return dict(self._info)

    def __getattr__(self, name: str) -> Any:
        raise LocalError(f"a local review does not call GitHub ({name})")
