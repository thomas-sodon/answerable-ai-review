"""Read a pull request's diff, from its list of files when GitHub refuses the diff.

GitHub refuses ``gh pr diff`` (HTTP 406) for a pull request over 300 files
or 20,000 lines.  :class:`DiffReader` then builds the diff from the patches
``pulls/{n}/files`` lists (:func:`diff_from_files`).  A file GitHub gives no
patch for, a file whose name could not be written into a diff, and the files
past the 3,000 GitHub lists are *omitted*: the review is incomplete, but the
run does not fail for them.  Every file the list names, omitted or not, is
still kept by name (:attr:`FilesDiff.paths`), for the checks that look at
every changed file.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any

from answerable.github import PRFile, PRFileList, diff_too_large
from answerable.scope import Coverage

logger = logging.getLogger("answerable")

# A patch line GitHub writes: a hunk header, a context, added or removed
# line, or "\ No newline at end of file".
_PATCH_LINE_RE = re.compile(r"(?:@@ .*|[ +\-\\].*|)")
# Characters a path may not hold in a diff header.
_UNSAFE_NAME_RE = re.compile(r'[\x00-\x1f\x7f"\\]|\A\s|\s\Z')


def _patch_ok(patch: str) -> bool:
    """Whether *patch* is hunks only, so nothing in it can start another file."""
    lines = patch.split("\n")
    return lines[0].startswith("@@ ") and all(_PATCH_LINE_RE.fullmatch(line) for line in lines)


def _chunk(file: PRFile) -> str:
    """The ``diff --git`` chunk for *file*, without its patch."""
    new = file.path
    old = file.previous_path or new
    lines = [f"diff --git a/{old} b/{new}"]
    if file.status == "renamed" and old != new:
        lines += [f"rename from {old}", f"rename to {new}"]
    elif file.status == "copied" and old != new:
        lines += [f"copy from {old}", f"copy to {new}"]
    lines.append("--- /dev/null" if file.status == "added" else f"--- a/{old}")
    lines.append("+++ /dev/null" if file.status == "removed" else f"+++ b/{new}")
    return "\n".join(lines) + "\n"


@dataclass(frozen=True)
class FilesDiff:
    """A diff built from a file list, and what it could not hold.

    ``coverage.files`` counts only the files left out of ``text``; the ones
    in it are counted when the diff is scoped.  ``paths`` is every path the
    list names, new and previous, the files left out of ``text`` included:
    ``coverage.omitted`` gives only a file's new path.
    """

    text: str
    coverage: Coverage
    paths: frozenset[str] = frozenset()


def diff_from_files(listing: PRFileList) -> FilesDiff:
    """The unified diff of *listing*'s patches, in its order.

    A file with changed lines but no usable patch is omitted (``no-patch``);
    one whose name holds a control character, a quote, a backslash or edge
    spaces is omitted (``file-name``); a file with nothing to show (a pure
    rename, a mode change, a binary file) gets its header alone.  Files the
    list does not reach count as ``unlisted``.
    """
    parts: list[str] = []
    coverage = Coverage()
    paths: set[str] = set()
    for file in listing.files:
        paths.update(name for name in (file.path, file.previous_path) if name)
        if any(_UNSAFE_NAME_RE.search(name) for name in (file.path, file.previous_path) if name):
            coverage.omitted.append((file.path, "file-name"))
            continue
        if file.patch is None:
            if file.changes > 0:
                coverage.omitted.append((file.path, "no-patch"))
            else:
                parts.append(_chunk(file))
            continue
        if not _patch_ok(file.patch):
            coverage.omitted.append((file.path, "no-patch"))
            continue
        parts.append(_chunk(file) + file.patch + ("" if file.patch.endswith("\n") else "\n"))
    if listing.total is not None and listing.total > len(listing.files):
        coverage.unlisted = listing.total - len(listing.files)
    coverage.files = len(coverage.omitted) + coverage.unlisted
    return FilesDiff("".join(parts), coverage, frozenset(paths))


@dataclass
class DiffReader:
    """Reads a pull request's diff for :func:`~answerable.pinning.fetch_pinned_diff`.

    ``listed`` is what the last :meth:`read` could not include, and
    ``paths`` every path the file list named (:attr:`FilesDiff.paths`); both
    are empty unless the diff was built from the file list (``from_files``).
    """

    host: Any
    listed: Coverage = field(default_factory=Coverage)
    from_files: bool = False
    paths: frozenset[str] = frozenset()

    def read(self, pr_number: int) -> str:
        self.listed, self.from_files, self.paths = Coverage(), False, frozenset()
        try:
            diff: str = self.host.get_pr_diff(pr_number)
        except Exception as exc:
            if not diff_too_large(exc):
                raise
        else:
            return diff
        logger.warning(
            "GitHub refused the diff of PR #%d as too large; building it from the list "
            "of changed files instead", pr_number,
        )
        built = diff_from_files(self.host.get_pr_files(pr_number))
        self.listed, self.from_files, self.paths = built.coverage, True, built.paths
        return built.text
