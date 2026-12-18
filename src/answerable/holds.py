"""The hold rule: when a verified finding that blocks may be held back (security rule S3).

Several posting steps hold a finding back because something on the pull
request already covers it: the dedupe session's match, the pairing of a
finding with one of the reviewer's own threads (one to one, the nearest
first), an issue that tracks it, an escalation to an issue, a "tracked in"
reply on the paired thread, a thread a "defect persists" reply reopens, a
resolved thread that a stated answer still keeps effectively open, and a
resolved thread whose dispute the reviewer accepted.  Each step has its own
rules.  The hold audit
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
      lines at most 5 apart, or, on an outdated thread or one without a
      line, the finding's title, as the thread's root or a "defect
      persists" reply of the reviewer's own on it carries it; an outdated
      thread's line is the one its comment was made on, in that commit's
      code, so a finding there whose code moved since is at its place only
      by its title; being paired with a thread up to 20 lines away is not
      enough); and still gating it
      (:meth:`~answerable.review.PRReviewer._thread_gates`).  An open thread
      does when its root's trusted facts block, or the reviewer's own last
      reply on it says the defect persists; an outdated thread holds only a
      nit or suggestion, unless that reply says so.  A resolved one holds
      no bug (a bug found again reopens it), and no finding once the
      reviewer itself resolved it as fixed.  A resolved thread that is
      effectively open is judged as the open thread it was: someone who
      cannot answer resolved it (a resolver whose permission is unread
      counts), and a stated answer by someone who can answer still stands
      on it.  A thread this run replies on that the defect persists gates
      as a bug.
    * *Additional findings* lines of the reviewer's own unedited review
      bodies, for a nit or suggestion only: on the finding's line with its
      title, else on its line, else in its file with its title, every one
      of them blocking.

(a') A dispute the reviewer accepted, for a finding of any severity: on
    the reviewer's own resolved thread at the finding's place, the
    reviewer's own unedited "Dispute accepted" note is its latest note; it
    follows a dispute by someone who can answer (write or admin access, or
    a trusted bot; an unread permission counts as no) that nobody else
    edited; the thread was resolved by the reviewer or by someone who can
    answer; and no later reply by someone who can answer (or whose
    permission is unread) says "fixed", "tracked" or "reopened".

(b) An item by a person who can answer and is not a bot, not the reviewer
    and not the pull request's author, that nobody else edited, for a nit
    or suggestion only, never a bug: the item the dedupe session matched it
    to, on a thread at the finding's place when it is a thread or a reply
    on one; or a "tracked in" reply on a thread at the finding's place
    (:meth:`~answerable.review.PRReviewer._link_holds`).

(b') A "tracked in" reply, for a finding of any severity: a reply on the
    reviewer's own thread that is paired with the finding and at its place,
    stating "tracked in" and naming an issue (not a mention such as "see
    #12"), by someone who can answer (a person or a trusted bot, never the
    reviewer or the pull request's author), that nobody else edited, made
    after the reviewer's latest "defect persists" reply on that thread, and
    not taken back by a later "fixed", "tracked" or "reopened" from someone
    who can answer (or whose permission is unread).  It also keeps the
    resolved thread from being reopened.

(c) An issue: one this run found tracking the finding
    (:meth:`~answerable.review.PRReviewer._tracking_issue`: an open
    ``ai-review`` issue that passes ``tracks``: its title matches the
    finding's, and either the reviewer opened it and its *File* line and
    title name this finding, or a person as in (b) opened it and it names
    the finding's file and two words of its title), or filed for it when
    escalating it; or a thread at the finding's place that the reviewer's
    own *Tracked in #N* reply links.  A bug found again on the reviewer's
    own resolved thread whose dispute the reviewer did not accept, but that
    someone who can answer resolved since (an overruled rejection), is
    escalated, so this rule holds it; if the escalation fails, the thread
    is reopened.  A finding found again on the reviewer's own resolved
    thread that is effectively open (see (a)), whose standing answer
    disputes it, is escalated too, as on the open thread it was, unless
    this run's fix check judged that dispute, as it does there; if the
    escalation fails, it is sorted as it would be there.

(d) What the docs promise besides: a nit or suggestion found again on the
    reviewer's own open, outdated thread, or on its own resolved thread
    that a person resolved, is not posted again (both gated it when they
    were posted); a dry run counts a finding as escalated where a real run
    would escalate it: on its own disputed thread at its place, or on the
    disputed thread in its file the dedupe session tied it to.

Anything else is posted, and counts toward the review's blocking count; a
bug paired with the reviewer's own resolved thread that no rule holds
reopens it, and is posted when the reopen fails.  Threads someone else
started hold nothing and are never reopened.  The audit says why in fixed
words (:data:`REASONS`).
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

