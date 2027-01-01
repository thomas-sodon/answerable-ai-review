"""Carrying the verdict of the last review forward (security rules S3, S7).

A review run on a pull request whose diff has not changed since Answerable
last reviewed all of it can skip every Claude session: the findings that
review posted are still on the pull request, and the replies check still
holds each of them to an answer.  :func:`decide` says whether it may.

It may only when every one of these holds, and on any doubt it may not (the
strict path is a full review, which costs time but never relaxes the gate):

* a marker key is set, and the reviewer identity is known;
* nothing was done to the reviewer's own reviews and comments
  (:func:`answerable.trust.find_tampering`), and that could be checked;
* the latest review the reviewer posted with a review marker is trusted:
  written by the reviewer, edited by nobody else, its ``mac`` right for the
  key (:meth:`~answerable.trust.TrustContext.signed_review_marker`);
* its marker says it is the last body of its run (``end=1``), that the
  run reviewed the whole diff and finished every pass (``complete=1``),
  that no issue held a finding back that no thread or review body at its
  place holds (``tracked=0``: whether the issue is still open is not
  known, and a closed one no longer tracks it), and
  that ``max_findings`` left no new finding out (``capped=0``: a full
  review of the same diff finds the posted ones in existing threads, so it
  posts those left out);
* it was posted with the same configuration hash, for the same full diff
  (``patch``), with the same title and description (``text``: the review
  compares the code with them, and editing them can fix a finding about
  them, or bring one back that was resolved as fixed), and on the same merge base when it recorded one;
* no thread the reviewer took part in was resolved, unless the reviewer
  resolved it itself as fixed (its last reply is the reviewer's own
  "resolved automatically" reply, and GitHub names the reviewer or nobody
  as who resolved it) before it posted that review.  A thread a later run
  resolved as fixed says the defect was gone from a later diff, not from
  the marked one: a revert brings the marked diff back with the defect, so
  it is reviewed again.  When either time is unknown it is reviewed again;
* no thread carries a dispute the fix check would judge
  (:meth:`~answerable.review.PRReviewer._disputes_to_judge`), when this
  run's review would run the fix check: it runs only in a full review, and
  a dispute posted since the marked review, or one an earlier run left
  unjudged, would otherwise answer its thread unjudged.  One the reviewer
  rejected is ended by its "Dispute not accepted" reply, so it does not
  stop a carry.

A run that posts nothing leaves no marker, so after a clean review the next
run on the same diff reviews it again.  Whether a run may try at all (review
mode on a ``pull_request`` event, the first attempt, not ``full-review``,
never a dry run) is the caller's question.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime

from answerable.github import ReviewRecord
from answerable.markers import REVIEW_MARKER, UNKNOWN_VALUE, parse_marker
from answerable.trust import Tampering, TrustContext

# Events whose review runs may carry a verdict forward: only ``pull_request``.
CARRY_EVENTS = frozenset({"pull_request"})


@dataclass(frozen=True)
class CarriedForward:
    """The review whose verdict a run carried forward: its database ID, and
    the commit its marker names (``-`` when it names none)."""

    review_id: int
    commit: str


@dataclass(frozen=True)
class ThreadFacts:
    """What :func:`decide` needs to know about one review thread.

    ``reviewer_involved`` is set when the reviewer wrote its root or any
    reply, or who wrote the root is unknown; ``resolved_by_reviewer`` when the
    reviewer resolved it as fixed, and ``resolved_at`` then says when: the
    time GitHub gives for the reviewer's "resolved automatically" reply
    (``""`` when unknown).  ``disputed`` is set when it carries a dispute
    the fix check of a full review would judge.
    """

    resolved: bool
    reviewer_involved: bool
    resolved_by_reviewer: bool
    resolved_at: str = ""
    disputed: bool = False


@dataclass(frozen=True)
class Carry:
    """What :func:`decide` found: the review carried forward, or ``None``,
    and why, in fixed words (``carried`` when it was)."""

    carried: CarriedForward | None
    reason: str


# Why a verdict was not carried forward, for the log.
REASONS = {
    "no-key": "marker-key is not set",
    "reviewer-unknown": "who the reviewer is could not be told",
    "tampering-unknown": "whether the reviewer's reviews were changed could not be checked",
    "tampered": "someone else changed the reviewer's reviews or comments",
    "no-review": "no earlier review by the reviewer has a review marker",
    "untrusted": "the latest review marker is not signed with the marker key, or the review was edited",
    "partial": "the latest review run did not finish posting",
    "incomplete": "the latest review did not read the whole diff or finish every pass",
    "tracked": "the latest review left findings out because open issues tracked them",
    "capped": "the latest review left findings out past max-findings",
    "config-changed": "the settings or instructions changed since the latest review",
    "diff-changed": "the diff changed since the latest review",
    "text-unknown": "the title and description the latest review read are not known",
    "text-changed": "the title or description changed since the latest review",
    "merge-base-unknown": "the merge base could not be read",
    "merge-base-changed": "the merge base changed since the latest review",
    "thread-resolved": "someone else resolved a review thread",
    "resolved-later": "a review thread was resolved as fixed after the latest review, or when is not known",
    "disputed": "a review thread has a dispute the fix check is to check",
    "carried": "the latest review covers this diff",
}


def _known(value: str | None) -> bool:
    return isinstance(value, str) and bool(value) and value != UNKNOWN_VALUE


def _time(value: object) -> datetime | None:
    """A time as GitHub writes one (ISO 8601 with a zone), or ``None``."""
    if not isinstance(value, str) or not value:
        return None
    try:
        found = datetime.fromisoformat(value)
    except ValueError:
        return None
    return found if found.tzinfo is not None else None


def _earlier(first: object, second: object) -> bool:
    """Whether the time *first* is surely before the time *second*: both
    known, and not the same (GitHub's times are whole seconds)."""
    a, b = _time(first), _time(second)
    return a is not None and b is not None and a < b


def latest_marked_review(ctx: TrustContext, reviews: Sequence[ReviewRecord]) -> ReviewRecord | None:
    """The latest review the reviewer posted that holds a review marker.

    Reviews without one (such as the empty review a thread reply makes) are
    passed over; whether the marker is trusted is not asked here.
    """
    for review in reversed(reviews):
        if not isinstance(review, ReviewRecord) or not isinstance(review.body, str):
            continue
        if ctx.is_reviewer(review.by.author) and parse_marker(review.body, REVIEW_MARKER) is not None:
            return review
    return None


def decide(
    ctx: TrustContext,
    reviews: Sequence[ReviewRecord],
    *,
    tampering: Sequence[Tampering] | None,
    threads: Iterable[ThreadFacts],
    patch: str,
    text: str,
    cfg: str,
    merge_base: str | None,
) -> Carry:
    """Whether this run may carry the verdict of the latest review forward.

    *reviews* are the pull request's reviews, oldest first; *tampering* what
    :func:`~answerable.trust.find_tampering` listed (``None``: it could not
    tell); *patch* the :func:`~answerable.markers.diff_hash` of the current
    full diff; *text* the :func:`~answerable.markers.text_hash` of the current
    title and description; *cfg* this run's configuration hash; *merge_base* the current
    merge base (``None``: unknown).
    """
    def no(reason: str) -> Carry:
        return Carry(None, reason)

    if not ctx.marker_key:
        return no("no-key")
    if ctx.reviewer is None:
        return no("reviewer-unknown")
    if tampering is None:
        return no("tampering-unknown")
    if tampering:
        return no("tampered")
    review = latest_marked_review(ctx, reviews)
    if review is None:
        return no("no-review")
    marker = ctx.signed_review_marker(review.body, review.by)
    if marker is None:
        return no("untrusted")
    if marker.flag("end") is not True:
        return no("partial")
    if marker.flag("complete") is not True:
        return no("incomplete")
    if marker.flag("tracked") is not False:
        return no("tracked")
    if marker.flag("capped") is not False:
        return no("capped")
    if not _known(cfg) or marker.get("cfg") != cfg:
        return no("config-changed")
    if not _known(patch) or marker.get("patch") != patch:
        return no("diff-changed")
    marked_text = marker.get("text")
    if not _known(marked_text):
        return no("text-unknown")
    if marked_text != text:
        return no("text-changed")
    marked_base = marker.get("mb")
    if _known(marked_base):
        if not _known(merge_base):
            return no("merge-base-unknown")
        if merge_base != marked_base:
            return no("merge-base-changed")
    for thread in threads:
        if thread.disputed:
            return no("disputed")
        if not thread.resolved or not thread.reviewer_involved:
            continue
        if not thread.resolved_by_reviewer:
            return no("thread-resolved")
        if not _earlier(thread.resolved_at, review.submitted_at):
            return no("resolved-later")
    sha = marker.get("sha")
    commit = sha if isinstance(sha, str) and _known(sha) else UNKNOWN_VALUE
    return Carry(CarriedForward(review_id=review.database_id, commit=commit), "carried")
