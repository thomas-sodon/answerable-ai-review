"""The hold rule: when a verified finding that blocks may be held back (security rule S3).

Several posting steps hold a finding back because something on the pull
request already covers it: the dedupe session's match, the title matcher's
match to one of the reviewer's threads, an issue that tracks it, an
escalation to an issue, a thread a "defect persists" reply reopens.  Each
step has its own rules.  The hold audit
(:meth:`answerable.review.PRReviewer._audit_holds`) runs once after all of
them, before posting, and re-checks every finding they held back that
blocks (:meth:`~answerable.policy.GatePolicy.blocks_finding`) against one
rule, from data GitHub gives and Answerable wrote, never from what the
model, the pull request's author or a commenter wrote.  A finding stays held
back only when one of these records carries it and keeps the gate honest:

(a) One of the reviewer's own records:

    * a review thread whose root the reviewer wrote, nobody else edited, and
      is shaped like a finding, while the pull request's author is known and
      someone else; at the finding's place
      (:meth:`~answerable.review.PRReviewer._at_place`: the same path, and
      lines at most 5 apart, or the title matcher's match, which compares no
      line on an outdated thread, or the title of a "defect persists" reply
      of the reviewer's own on it; an outdated thread's line is the one its
      comment was made on, in that commit's code, so a finding there whose
      code moved since is at its place only by its title); and still
      gating it
      (:meth:`~answerable.review.PRReviewer._thread_gates`).  An open thread
      does when its root's trusted facts block, or the reviewer's own last
      reply on it says the defect persists; an outdated one holds no bug
      (the replies check lets it pass) unless that reply says so.  A
      resolved one holds no bug (a bug found again reopens it), and no
      finding once the reviewer itself resolved it as fixed.  A thread this
      run replies on that the defect persists gates as a bug.
    * *Additional findings* lines of the reviewer's own unedited review
      bodies, for a nit or suggestion only: on the finding's line with its
      title, else on its line, else in its file with its title, every one
      of them blocking.

(b) An item by a person with push access who is not a bot, not the
    reviewer and not the pull request's author, that nobody else edited,
    for a nit or suggestion only, never a bug: the item the dedupe session
    matched it to, on a thread at the finding's place when it is a thread
    or a reply on one; or a reply naming an issue on a thread at the
    finding's place (:meth:`~answerable.review.PRReviewer._link_holds`).

(c) An issue: one this run found tracking the finding
    (:meth:`~answerable.review.PRReviewer._tracking_issue`: an open issue
    the reviewer opened with the ``ai-review`` label whose *File* line and
    title name this finding, or one a person as in (b) opened that names
    its file and two words of its title), or filed for it when escalating
    it; or a thread at the finding's place that the reviewer's own
    *Tracked in #N* reply links.

(d) What the docs promise besides: a nit or suggestion found again on the
    reviewer's own open, outdated thread, or on its own resolved thread
    that a person resolved, is not posted again (both gated it when they
    were posted); a dry run counts a finding as escalated where a real run
    would escalate it: on its own disputed thread at its place, or on the
    disputed thread in its file the dedupe session tied it to.

Anything else is posted, and counts toward the review's blocking count.
The audit says why in fixed words (:data:`REASONS`).
"""

from __future__ import annotations

# Why the audit posted a finding a step had held back: the furthest any
# record got toward holding it.  Fixed words for the run record (keys) and
# the job summary and log (values).
REASONS: dict[str, str] = {
    "no-record": "posted: no trusted record carries it",
    "untrusted": "posted: what held it back is not a trusted record",
    "elsewhere": "posted: what held it back is about another place",
    "not-gating": "posted: what held it back no longer gates it",
}
# How far each reason got: a record that is trusted, at the finding's place,
# but does not gate it got furthest.
RANK: dict[str, int] = {reason: rank for rank, reason in enumerate(REASONS)}


def further(first: str, second: str) -> str:
    """The reason of *first* and *second* that got further (:data:`RANK`)."""
    return second if RANK.get(second, 0) > RANK.get(first, 0) else first

