"""Pin a review to one head commit, and check what the working directory holds.

``gh pr diff`` returns no commit, so the head is read before and after the
diff: if it moved, the diff is fetched again, at most twice, before the run
fails.  The review is posted with that commit as ``commit_id``, so its comments
land on the lines that were reviewed.

The review and fix-check sessions read files from the working directory.
:func:`checkout_state` says whether that is the head (or GitHub's merge commit
for it); when it is not, or cannot be told, the fix check is skipped, since it
would judge threads against other code.
"""

from __future__ import annotations

import logging
import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from answerable.github import GitHubError, refusal_detail

logger = logging.getLogger("answerable")

_COMMIT_SHA_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
# Fetches of the diff: the first, and at most two more if the head moved.
DIFF_ATTEMPTS = 3

CheckoutState = Literal["head", "merge", "other", "unknown"]
_COMMIT_REFUSED_RE = re.compile(r"commit[_ ]?id|no commit found for sha", re.IGNORECASE)


class HeadMovedError(GitHubError):
    """The pull request's head moved while the review read or posted it."""


def is_commit_sha(value: object) -> bool:
    """Whether *value* is a full commit ID (SHA-1 or SHA-256, lowercase hex)."""
    return isinstance(value, str) and _COMMIT_SHA_RE.fullmatch(value) is not None


def refused_commit(exc: GitHubError) -> bool:
    """Whether GitHub refused a review (HTTP 422) over its ``commit_id``.

    The commit is no longer part of the pull request, such as after a
    force-push since the diff was read.  An ordinary push is not refused:
    GitHub accepts an older commit still in the pull request, and the review
    lands on it.  Never retried without ``commit_id``: that would post the
    comments against a commit nobody reviewed.
    """
    detail = refusal_detail(exc)
    return detail is not None and _COMMIT_REFUSED_RE.search(detail) is not None


def read_head(host: Any, pr_number: int) -> str | None:
    """The PR's head commit from *host*, or ``None`` when the host cannot say.

    A host without ``get_pr_head_sha``, or one whose answer is not a commit
    ID (a test double), gives ``None``; a real host raises on failure.
    """
    reader = getattr(host, "get_pr_head_sha", None)
    if not callable(reader):
        return None
    value = reader(pr_number)
    return value if is_commit_sha(value) else None


def fetch_pinned_diff(
    host: Any, pr_number: int, read: Callable[[int], str] | None = None,
) -> tuple[str, str | None]:
    """The PR's diff and the head commit it is the diff of.

    Raises :class:`HeadMovedError` when the head moved during each of
    :data:`DIFF_ATTEMPTS` fetches.  The commit is ``None`` when the host
    cannot say; the diff is then the one ``gh pr diff`` gave.  *read* reads
    the diff (default ``host.get_pr_diff``), such as
    :meth:`answerable.diffsource.DiffReader.read`.
    """
    read_diff = read if read is not None else host.get_pr_diff
    before = read_head(host, pr_number)
    for attempt in range(1, DIFF_ATTEMPTS + 1):
        diff = read_diff(pr_number)
        after = read_head(host, pr_number) if before is not None else None
        if after == before:
            return diff, after
        logger.warning(
            "The pull request's head moved while its diff was read (attempt %d of %d)",
            attempt, DIFF_ATTEMPTS,
        )
        before = after
    raise HeadMovedError(
        f"The pull request's head moved during each of {DIFF_ATTEMPTS} reads of its diff",
    )


def _git(root: Path, *args: str, timeout: int = 15) -> str | None:
    try:
        done = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True, text=True, timeout=timeout, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def checkout_state(root: Path, head_sha: str | None) -> CheckoutState:
    """What the git checkout at *root* holds, compared with *head_sha*.

    ``head``: HEAD is the head commit.  ``merge``: HEAD is a merge commit whose
    second parent is the head (what ``actions/checkout`` checks out for a
    ``pull_request`` event).  ``other``: anything else.  ``unknown``: no head
    commit to compare, or git could not read the checkout.
    """
    if not is_commit_sha(head_sha):
        return "unknown"
    head = _git(root, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")
    if head is None or not is_commit_sha(head.strip()):
        return "unknown"
    if head.strip() == head_sha:
        return "head"
    # cat-file works in a shallow clone, where HEAD^2 may not resolve.
    commit = _git(root, "cat-file", "commit", "HEAD")
    if commit is None:
        return "unknown"
    parents = []
    for line in commit.splitlines():
        if not line:
            break
        if line.startswith("parent "):
            parents.append(line.split(" ", 1)[1].strip())
    if len(parents) >= 2 and parents[1] == head_sha:
        return "merge"
    return "other"
