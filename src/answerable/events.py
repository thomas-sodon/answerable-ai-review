"""What the GitHub Actions event says: its name, its payload, and the pull
request a merge queue run is for.

The payload (``GITHUB_EVENT_PATH``) and ``GITHUB_REF`` come from the runner,
not from the pull request; still, every value is checked before it is used.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

# A merge queue's branch: gh-readonly-queue/<base>/pr-<number>-<head sha>.
MERGE_QUEUE_REF_RE = re.compile(
    r"^(?:refs/heads/)?gh-readonly-queue/.+/pr-(\d+)-[0-9a-f]{40}$", re.ASCII,
)
# An event name as GitHub writes one, for the run record.
_EVENT_NAME_RE = re.compile(r"[a-z_]{1,40}")
# Largest payload read; GitHub's are far smaller.
MAX_PAYLOAD_BYTES = 25 * 1024 * 1024
# Events whose payload names the pull request, and its head commit then.
PULL_REQUEST_EVENTS = frozenset({
    "pull_request", "pull_request_target", "pull_request_review", "pull_request_review_comment",
})
_COMMIT_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


class EventError(Exception):
    """The event payload cannot be read, or says nothing usable."""


def event_name(environ: Mapping[str, str] | None = None) -> str | None:
    """``GITHUB_EVENT_NAME`` when it looks like an event name, else ``None``."""
    value = (os.environ if environ is None else environ).get("GITHUB_EVENT_NAME", "")
    return value if _EVENT_NAME_RE.fullmatch(value) else None


def read_payload(path: str | None) -> dict[str, Any]:
    """The event payload at *path*; :class:`EventError` when it is missing,
    too large, or not a JSON object."""
    if not path:
        raise EventError("GITHUB_EVENT_PATH is not set")
    try:
        target = Path(path)
        if target.stat().st_size > MAX_PAYLOAD_BYTES:
            raise EventError("the event payload is too large")
        payload = json.loads(target.read_text(encoding="utf-8"))
    except EventError:
        raise
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise EventError(f"the event payload cannot be read ({type(exc).__name__})") from exc
    if not isinstance(payload, dict):
        raise EventError("the event payload is not an object")
    return payload


def merge_queue_pr(refs: Iterable[object]) -> int | None:
    """The one pull request the merge queue *refs* name, or ``None``.

    Every ref given must be a merge queue branch, and all must name the same
    pull request; an empty list names none.
    """
    numbers: set[int] = set()
    for ref in refs:
        match = MERGE_QUEUE_REF_RE.fullmatch(ref) if isinstance(ref, str) else None
        if match is None or len(match.group(1)) > 9:
            return None
        numbers.add(int(match.group(1)))
    if len(numbers) != 1:
        return None
    number = numbers.pop()
    return number if number > 0 else None


def merge_group_refs(environ: Mapping[str, str] | None = None) -> list[object]:
    """The refs a ``merge_group`` run names its branch by: the payload's
    ``merge_group.head_ref`` (when the payload has one) and ``GITHUB_REF``.

    Raises :class:`EventError` when ``GITHUB_EVENT_PATH`` is set but cannot
    be read.
    """
    env = os.environ if environ is None else environ
    refs: list[object] = []
    path = env.get("GITHUB_EVENT_PATH")
    if path:
        group = read_payload(path).get("merge_group")
        if isinstance(group, dict) and "head_ref" in group:
            refs.append(group.get("head_ref"))
    github_ref = env.get("GITHUB_REF")
    if github_ref:
        refs.append(github_ref)
    return refs


def pull_request_head(environ: Mapping[str, str] | None = None) -> str | None:
    """The pull request's head commit as the event names it
    (``pull_request.head.sha``): the commit a check of the run is posted on.

    ``None`` when the event is not one of :data:`PULL_REQUEST_EVENTS`.  For
    one that is, :class:`EventError` when the payload cannot be read or
    names no commit.
    """
    env = os.environ if environ is None else environ
    if event_name(env) not in PULL_REQUEST_EVENTS:
        return None
    pull = read_payload(env.get("GITHUB_EVENT_PATH")).get("pull_request")
    head = pull.get("head") if isinstance(pull, dict) else None
    sha = head.get("sha") if isinstance(head, dict) else None
    if not isinstance(sha, str) or not _COMMIT_RE.fullmatch(sha):
        raise EventError("the event payload names no head commit for the pull request")
    return sha
