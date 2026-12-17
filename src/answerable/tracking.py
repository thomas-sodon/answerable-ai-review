"""Which open issues may track a finding, and which replies link a thread to one.

Both keep a finding from being posted, so both follow rule S3
(:mod:`answerable.trust`).

An open issue may track a finding (:class:`IssueTracker`) only when it was
opened by the reviewer identity as an escalation (label
:data:`~answerable.trust.ESCALATION_LABEL`), or by a person with push access
to the repository who is not the pull request's author.  Nobody else may
have edited its text, and whoever set its current title must be one of
those too.  Which finding a person's issue tracks is still decided by
keywords (:meth:`answerable.review.PRReviewer._issue_matches`); an
escalation tracks only the finding it was filed for: its file line and its
title (:meth:`answerable.review.PRReviewer._escalation_matches`).

A review thread is linked to an issue (:func:`links_issue`) by a reply that
names it explicitly: ``#123`` right after *tracked*, *tracking*, *issue*,
*see*, *in* or *fixed by*, or the URL of an issue of this repository on
this host.  A bare ``#123`` elsewhere in a sentence is not a link, and the
model-written root of a thread never links it.  The reply must be by a
person with push access who is not the pull request's author, as for an
issue, or the reviewer's Python-written "Tracked in #N" escalation reply;
the reviewer's "defect persists" and "resolved automatically" replies hold
the model's words and never link a thread
(:meth:`answerable.review.PRReviewer._reply_may_link`).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from answerable.github import IssueRecord
from answerable.identity import Actor, same_actor
from answerable.trust import ESCALATION_LABEL, TrustContext

logger = logging.getLogger("answerable")

_SHORT_REFERENCE_RE = re.compile(
    r"\b(?:tracked|tracking|issue|see|in|fixed[ \t]+by)[ \t]*:?[ \t]*\[?#\d{1,9}\b",
    re.IGNORECASE,
)
# Most push-permission lookups one run makes for issue authors; the issues
# of any further author do not track findings.
MAX_PERMISSION_LOOKUPS = 20


def _issue_url_re(repo: str, host: str) -> re.Pattern[str] | None:
    owner, sep, name = repo.partition("/")
    if not sep or not owner or not name or "/" in name or not host:
        return None
    return re.compile(
        rf"https?://{re.escape(host)}/{re.escape(owner)}/{re.escape(name)}/issues/\d{{1,9}}\b",
        re.IGNORECASE,
    )


def links_issue(text: object, *, repo: str, host: str) -> bool:
    """Whether *text* names an issue explicitly (see the module docstring)."""
    if not isinstance(text, str) or not text:
        return False
    if _SHORT_REFERENCE_RE.search(text):
        return True
    url = _issue_url_re(repo, host)
    return url is not None and url.search(text) is not None


@dataclass
class IssueTracker:
    """The open issues that may track a finding on one pull request.

    *has_push* answers whether a login has push access to the repository;
    at most :data:`MAX_PERMISSION_LOOKUPS` distinct logins are asked about.
    """

    ctx: TrustContext
    issues: list[IssueRecord]
    has_push: Callable[[str], bool]
    _verdicts: dict[int, bool] = field(default_factory=dict)
    _people: dict[str, bool] = field(default_factory=dict)

    def _may_open(self, actor: Actor | None) -> bool:
        """Whether *actor* may open or retitle an issue that tracks a finding."""
        if actor is None or same_actor(actor, self.ctx.pr_author):
            return False
        if self.ctx.is_reviewer(actor):
            return True
        if actor.is_bot:
            return False
        if actor.login not in self._people:
            if len(self._people) >= MAX_PERMISSION_LOOKUPS:
                logger.info(
                    "Asked about %d issue authors' access already; issues by others "
                    "do not count as tracking findings", MAX_PERMISSION_LOOKUPS,
                )
                return False
            self._people[actor.login] = self.has_push(actor.login) is True
        return self._people[actor.login]

    def may_track(self, issue: IssueRecord) -> bool:
        """Whether *issue* may keep a finding from being posted."""
        if issue.number in self._verdicts:
            return self._verdicts[issue.number]
        verdict = self._judge(issue)
        self._verdicts[issue.number] = verdict
        return verdict

    def _judge(self, issue: IssueRecord) -> bool:
        if not self.ctx.can_suppress(issue.by):
            return False
        author = issue.by.author
        if issue.title_by is None:
            return False
        if not same_actor(issue.title_by, author) and not self._may_open(issue.title_by):
            return False
        if self.ctx.is_reviewer(author):
            return ESCALATION_LABEL in issue.labels
        return self._may_open(author)

    def opened_by_reviewer(self, issue: IssueRecord) -> bool:
        """Whether the reviewer identity opened *issue*: an escalation, if
        :meth:`may_track` accepts it."""
        return self.ctx.is_reviewer(issue.by.author)

    def find(self, matches: Callable[[IssueRecord], bool]) -> IssueRecord | None:
        """The first issue that *matches* and :meth:`may_track`, or ``None``."""
        for issue in self.issues:
            if matches(issue) and self.may_track(issue):
                return issue
        return None


def issue_records(value: object) -> list[IssueRecord]:
    """The :class:`IssueRecord` items of what a host returned (none if not a list)."""
    items: Iterable[object] = value if isinstance(value, list) else ()
    return [item for item in items if isinstance(item, IssueRecord)]
