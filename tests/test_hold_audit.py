"""The hold audit: a blocking finding a step held back is posted unless a
trusted record holds it (answerable.holds, PRReviewer._audit_holds).

One test per withholding path whose input someone untrusted controls (the
model's dedupe answer, the pull request's author, any commenter, a reply
shaped like the reviewer's), each showing the finding gets posted; then the
honest cases, which must hold as before.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from hosts import MAINTAINER, OUTSIDER, PR_AUTHOR, REVIEWER, comment_node, issue_record, trusted, written

from answerable import cli
from answerable.github import GitHubError
from answerable.holds import RANK, REASONS, further
from answerable.identity import Actor, Authorship
from answerable.markers import _AUTO_RESOLVED_MARKER, _DEFECT_PERSISTS_MARKER, finding_marker
from answerable.report import RunReport
from answerable.review import (
    _OVERFLOW_SENTINEL_CLOSE,
    _OVERFLOW_SENTINEL_OPEN,
    DuplicateFinding,
    FixedThread,
    PersistingFinding,
    PostReviewResult,
    PRReviewer,
    ReviewFinding,
    ReviewResult,
    ReviewThread,
    WithheldFinding,
)
from answerable.sdk import QueryResult, QueryUsage
from answerable.settings import Settings

ROBOT = Actor("helper-bot[bot]", True)
TITLE = "Unchecked divide when computing y"
OWN = f"\U0001f41b **{TITLE}**\n\nx / 0 raises.\n\n{finding_marker('bug')}"
OWN_NIT = f"\u270f\ufe0f **Typo in the error message**\n\nrecieve.\n\n{finding_marker('nit')}"


def _bug(
    title: str = TITLE, *, file: str = "app/a.py", line: int = 2, severity: str = "bug",
) -> ReviewFinding:
    return ReviewFinding(
        file=file, line=line, severity=severity, title=title,
        description="y divides by zero", fix_plan="guard x",
    )


def _nit(title: str = "Typo in the error message", *, file: str = "app/a.py", line: int = 2) -> ReviewFinding:
    return _bug(title, file=file, line=line, severity="nit")


def _node(
    thread_id: str = "PRRT_0", body: str = OWN, *, by: Actor = REVIEWER, resolved: bool = False,
    outdated: bool = False, path: str = "app/a.py", line: int = 2, comment_id: int = 100,
    replies: tuple[tuple[str, Actor], ...] = (), edited_by: Actor | None = None,
    resolved_by: Actor | None = None,
) -> dict[str, Any]:
    root = comment_node(body, by=by, edited_by=edited_by, databaseId=comment_id, path=path, line=line)
    node: dict[str, Any] = {
        "id": thread_id, "isResolved": resolved, "isOutdated": outdated,
        "comments": {"nodes": [root, *(comment_node(b, by=a) for b, a in replies)]},
    }
    if resolved_by is not None:
        node["resolvedBy"] = {"__typename": "Bot" if resolved_by.is_bot else "User",
                              "login": resolved_by.login.removesuffix("[bot]")}
    return node


def _host(
    nodes: list[dict[str, Any]], *, issues: list[dict[str, Any]] | None = None,
    bodies: list[str] | None = None, push: dict[str, bool] | None = None,
) -> MagicMock:
    host = MagicMock()
    host.get_pr_review_threads.return_value = nodes
    host.list_issues.return_value = issues or []
    host.get_pr_review_bodies.return_value = bodies or []
    host.get_pr_comment_bodies.return_value = []
    host.unresolve_review_thread.return_value = True
    host.create_issue.return_value = 99
    trusted(host)
    access = {MAINTAINER.login: True, **(push or {})}
    host.get_push_permission.side_effect = lambda login: access.get(login, False)
    return host


def _reviewer(host: MagicMock, settings: Settings | None = None) -> PRReviewer:
    return PRReviewer("owner/repo", code_host=host, verify_findings=False, settings=settings)


def _thread(node: dict[str, Any]) -> ReviewThread:
    (thread,) = PRReviewer._parse_review_threads([node])
    return thread


def _dup(
    finding: ReviewFinding, *, by: Actor | None = REVIEWER, item: str = "T0",
    node: dict[str, Any] | None = None, edited_by: Actor | None = None,
) -> DuplicateFinding:
    return DuplicateFinding(
        finding=finding, existing=f"{item} (item)", reason="same",
        thread=_thread(node) if node is not None else None, item=item,
        by=written(by, edited_by=edited_by) if by is not None else None,
    )


def _post(
    host: MagicMock, findings: list[ReviewFinding] | None = None, *,
    duplicates: list[DuplicateFinding] | None = None,
    persisting: list[PersistingFinding] | None = None,
    disputed: list[DuplicateFinding] | None = None,
    settings: Settings | None = None,
) -> PostReviewResult:
    return _reviewer(host, settings).post_review(
        1, findings or [], "S", diff=None, persisting=persisting, disputed_matches=disputed,
        duplicates=duplicates,
    )


def _posted_bodies(host: MagicMock) -> list[str]:
    bodies: list[str] = []
    for call in host.post_pr_review.call_args_list:
        payload = call.args[1]
        bodies.append(payload.get("body", ""))
        bodies.extend(c["body"] for c in payload.get("comments", []))
    return bodies


def _reasons(result: PostReviewResult) -> list[str]:
    return [a.reason for a in result.audited]


# ------------------------------------------------------------------
# The reasons
# ------------------------------------------------------------------


def test_reasons_are_fixed_words_ranked_by_how_far_a_record_got() -> None:
    assert list(REASONS) == ["no-record", "untrusted", "elsewhere", "not-gating"]
    assert all(text.startswith("posted: ") for text in REASONS.values())
    assert further("untrusted", "elsewhere") == "elsewhere"
    assert further("not-gating", "no-record") == "not-gating"
    assert RANK["no-record"] < RANK["not-gating"]


# ------------------------------------------------------------------
# One test per withholding path: untrusted provenance gets posted
# ------------------------------------------------------------------


class TestDedupeThreadHolds:
    """_dedupe -> _holds_finding: the dedupe session (model text) chose the item."""

    def test_own_thread_in_another_file_does_not_hold_a_bug(self) -> None:
        host = _host([_node()])
        bug = _bug("Leaked file handle", file="app/b.py", line=40)
        result = _post(host, duplicates=[_dup(bug, node=_node())])
        assert result.posted == [bug]
        assert _reasons(result) == ["elsewhere"]

    def test_own_thread_far_from_the_line_does_not_hold_a_bug(self) -> None:
        host = _host([_node()])
        bug = _bug("Leaked file handle", line=40)
        result = _post(host, duplicates=[_dup(bug, node=_node())])
        assert result.posted == [bug] and _reasons(result) == ["elsewhere"]

    def test_own_open_thread_far_from_the_line_does_not_hold_its_title_either(self) -> None:
        # Two defects in one file often get one title: 13 lines away, the
        # thread's own title does not put the finding at its place.
        host = _host([_node()])
        bug = _bug(line=15)
        result = _post(host, duplicates=[_dup(bug, node=_node())])
        assert result.posted == [bug] and _reasons(result) == ["elsewhere"]

    @staticmethod
    def _outdated_nit_node() -> dict[str, Any]:
        # GitHub gives an outdated comment no line, only the line it was made
        # on in its own commit.
        node = _node(body=OWN_NIT, outdated=True)
        root = node["comments"]["nodes"][0]
        root["line"], root["originalLine"] = None, 2
        return node

    @pytest.mark.parametrize(("line", "held"), [(5, True), (12, False)])
    def test_a_reworded_nit_on_an_outdated_thread_is_held_only_near_its_original_line(
        self, line: int, held: bool,
    ) -> None:
        node = self._outdated_nit_node()
        host = _host([node])
        nit = _nit("Unclear wording in the error text", line=line)
        result = _post(host, duplicates=[_dup(nit, node=node)])
        if held:
            assert result.posted == [] and result.audited == []
        else:
            assert result.posted == [nit] and _reasons(result) == ["elsewhere"]

    def test_a_nit_on_an_outdated_thread_with_its_title_is_held_wherever_it_moved(self) -> None:
        node = self._outdated_nit_node()
        host = _host([node])
        nit = _nit(line=40)
        result = _post(host, duplicates=[_dup(nit, node=node)])
        assert result.posted == [] and result.audited == []

    def test_a_thread_whose_root_the_pr_author_wrote_holds_nothing(self) -> None:
        node = _node(by=PR_AUTHOR)
        host = _host([node])
        bug = _bug()
        result = _post(host, duplicates=[_dup(bug, by=PR_AUTHOR, node=node)])
        assert result.posted == [bug] and _reasons(result) == ["untrusted"]

    def test_the_reviewers_root_edited_by_someone_else_holds_nothing(self) -> None:
        node = _node(edited_by=PR_AUTHOR)
        host = _host([node])
        bug = _bug()
        result = _post(host, duplicates=[_dup(bug, node=node, edited_by=PR_AUTHOR)])
        assert result.posted == [bug] and _reasons(result) == ["untrusted"]

    def test_a_cited_thread_gone_by_posting_time_holds_nothing(self) -> None:
        host = _host([])
        bug = _bug()
        result = _post(host, duplicates=[_dup(bug, node=_node())])
        assert result.posted == [bug] and _reasons(result) == ["no-record"]

    def test_a_nit_on_a_thread_the_reviewer_resolved_as_fixed_is_posted(self) -> None:
        node = _node(
            body=OWN_NIT, resolved=True, resolved_by=REVIEWER,
            replies=((f"{_AUTO_RESOLVED_MARKER}: fixed in abc.", REVIEWER),),
        )
        host = _host([node])
        nit = _nit()
        result = _post(host, duplicates=[_dup(nit, node=node)])
        assert result.posted == [nit] and _reasons(result) == ["not-gating"]

    def test_an_open_thread_whose_root_does_not_block_holds_no_blocking_finding(self) -> None:
        # Posted as pre-existing under pre_existing = "non-blocking"; found again
        # as new code. The dedupe left it as a plain duplicate of a resolved thread.
        body = f"\u270f\ufe0f **Typo in the error message**\n\nrecieve.\n\n{finding_marker('nit', pre_existing=True)}"
        node = _node(body=body, resolved=True)
        host = _host([node])
        nit = _nit()
        settings = Settings().replace(pre_existing="non-blocking", fail_on="nit")
        result = _post(host, duplicates=[_dup(nit, node=node)], settings=settings)
        assert result.posted == [nit] and _reasons(result) == ["not-gating"]


class TestReopeningHold:
    """_dedupe: held because another finding of the run reopens that thread."""

    def test_a_reopened_thread_at_another_place_holds_nothing(self) -> None:
        node = _node(resolved=True)
        host = _host([node])
        persisting = PersistingFinding(finding=_bug(), thread=_thread(node), existing="T0", reason="same")
        other = _bug("Leaked file handle", line=40)
        result = _post(host, persisting=[persisting], duplicates=[_dup(other, node=node)])
        assert result.reopened == [persisting.finding]
        assert result.posted == [other] and _reasons(result) == ["elsewhere"]


class TestIssueLinkHold:
    """_dedupe and _categorize_by_thread_state: a thread an issue link tracks."""

    def test_a_link_the_pr_author_wrote_holds_nothing(self) -> None:
        node = _node(by=PR_AUTHOR, replies=(("Tracked in #12", PR_AUTHOR),))
        host = _host([node])
        bug = _bug()
        result = _post(host, duplicates=[_dup(bug, by=PR_AUTHOR, node=node)])
        assert result.posted == [bug] and _reasons(result) == ["untrusted"]

    def test_a_maintainers_link_on_a_thread_in_another_file_holds_nothing(self) -> None:
        node = _node(by=OUTSIDER, path="app/b.py", replies=(("Tracked in #12", MAINTAINER),))
        host = _host([node])
        bug = _bug()
        result = _post(host, duplicates=[_dup(bug, by=OUTSIDER, node=node)])
        assert result.posted == [bug] and _reasons(result) == ["elsewhere"]

    def test_a_maintainers_see_link_on_a_thread_in_another_file_holds_nothing(self) -> None:
        # Only "tracked in" makes a link that holds (main's rule): a "See #12"
        # is no record at all, so the outsider's thread is all there is.
        node = _node(by=OUTSIDER, path="app/b.py", replies=(("See #12", MAINTAINER),))
        host = _host([node])
        bug = _bug()
        result = _post(host, duplicates=[_dup(bug, by=OUTSIDER, node=node)])
        assert result.posted == [bug] and _reasons(result) == ["untrusted"]

    def test_a_link_by_someone_without_push_access_holds_nothing(self) -> None:
        node = _node(by=OUTSIDER, replies=(("See #12", OUTSIDER),))
        host = _host([node])
        bug = _bug()
        result = _post(host, duplicates=[_dup(bug, by=OUTSIDER, node=node)])
        assert result.posted == [bug] and _reasons(result) == ["untrusted"]

    def test_a_maintainers_link_holds_no_bug(self) -> None:
        # A person's record holds a nit or suggestion only (part (b)), a link
        # reply included: the issue it names may be about anything at all.
        node = _node(
            by=OUTSIDER, body="Is this loop bound right?",
            replies=(("Tracked in #12 for the plan on this loop.", MAINTAINER),),
        )
        host = _host([node])
        bug = _bug("Off-by-one lets the index run past the buffer", line=5)
        result = _post(host, duplicates=[_dup(bug, by=OUTSIDER, node=node)])
        assert result.posted == [bug] and _reasons(result) == ["not-gating"]

    def test_a_maintainers_see_link_holds_no_bug(self) -> None:
        # "See #12" is no holding link (main's rule): the bug is posted, and
        # the outsider's thread is the only record left.
        node = _node(
            by=OUTSIDER, body="Is this loop bound right?",
            replies=(("See #12 for the plan on this loop.", MAINTAINER),),
        )
        host = _host([node])
        bug = _bug("Off-by-one lets the index run past the buffer", line=5)
        result = _post(host, duplicates=[_dup(bug, by=OUTSIDER, node=node)])
        assert result.posted == [bug] and _reasons(result) == ["untrusted"]

    def test_a_maintainers_link_on_the_reviewers_resolved_thread_holds_no_bug(self) -> None:
        # A resolved thread never holds a bug, and a person's link holds none
        # either: the bug found again there reopens that very thread, as
        # without the link, rather than being posted beside it.
        node = _node(resolved=True, resolved_by=PR_AUTHOR, replies=(("see #12", MAINTAINER),))
        host = _host([node])
        bug = _bug()
        result = _post(host, [bug])
        assert result.reopened == [bug] and result.posted == [] and result.audited == []
        host.reply_to_review_comment.assert_called_once()
        assert host.reply_to_review_comment.call_args.args[1:2] == (100,)
        assert host.reply_to_review_comment.call_args.args[2].startswith(_DEFECT_PERSISTS_MARKER)
        host.unresolve_review_thread.assert_called_once_with("PRRT_0")

    def test_a_bug_a_maintainer_keeps_linking_is_reopened_not_posted_again(self) -> None:
        # Each run used to post the bug as a new thread beside the linked
        # one; once that one was resolved too, the next run posted a third.
        # The title matcher keeps choosing the oldest thread, which is now
        # reopened every time, so no thread is added.
        linked = _node(resolved=True, resolved_by=PR_AUTHOR, replies=(("see #12", MAINTAINER),))
        posted_beside = _node("PRRT_1", comment_id=101, resolved=True, resolved_by=PR_AUTHOR)
        host = _host([linked, posted_beside])
        bug = _bug()
        result = _post(host, [bug])
        assert result.reopened == [bug] and result.posted == [] and result.audited == []
        assert host.reply_to_review_comment.call_args.args[1:2] == (100,)
        host.unresolve_review_thread.assert_called_once_with("PRRT_0")

    def test_a_maintainers_link_on_the_reviewers_outdated_thread_holds_no_bug(self) -> None:
        node = _node(outdated=True, replies=(("see #12", MAINTAINER),))
        host = _host([node])
        bug = _bug()
        result = _post(host, [bug])
        assert result.posted == [] and result.audited == []
        host.reply_to_review_comment.assert_called_once()
        assert host.reply_to_review_comment.call_args.args[2].startswith(_DEFECT_PERSISTS_MARKER)
        host.unresolve_review_thread.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_bug_reopened_past_a_maintainers_link_is_resolved_once_fixed(self) -> None:
        # The run that finds the bug again reopens the linked thread with the
        # "defect persists" reply; once the code is fixed, the fix check must
        # resolve it again, or the replies check stays red for a defect that
        # is gone until a person answers.
        linked = _node(resolved=True, resolved_by=PR_AUTHOR, replies=(("see #12", MAINTAINER),))
        host = _host([linked])
        assert _post(host, [_bug()]).reopened
        persists = host.reply_to_review_comment.call_args.args[2]
        reopened = _node(replies=(("see #12", MAINTAINER), (persists, REVIEWER)))
        host = _host([reopened])
        host.get_pr_diff.return_value = (
            "diff --git a/app/a.py b/app/a.py\n--- a/app/a.py\n+++ b/app/a.py\n"
            "@@ -1,2 +1,3 @@\n x = 1\n+y = x / 1 if x else 0\n z = 2\n"
        )
        host.get_pr_info.return_value = {"title": "Guard y", "body": ""}
        host.resolve_review_thread.return_value = True
        reviewer = _reviewer(host)
        answers = [
            QueryResult(response=json.dumps({"summary": "s", "findings": []}), usage=QueryUsage()),
            QueryResult(
                response=json.dumps({"verdicts": [{"id": 0, "verdict": "fixed", "reason": "x is checked"}]}),
                usage=QueryUsage(),
            ),
        ]
        with patch("answerable.review.query", new_callable=AsyncMock, side_effect=answers):
            review = await reviewer.review(1)
        assert [entry.thread.thread_id for entry in review.fixed] == ["PRRT_0"]
        out = reviewer.post_review(1, [], "S", diff=review.diff, fixed=review.fixed)
        assert [thread.thread_id for thread in out.resolved] == ["PRRT_0"]
        auto = host.reply_to_review_comment.call_args.args[2]
        assert auto.startswith(_AUTO_RESOLVED_MARKER)
        after = _thread(_node(
            resolved=True, resolved_by=REVIEWER,
            replies=(("see #12", MAINTAINER), (persists, REVIEWER), (auto, REVIEWER)),
        ))
        assert not reviewer._thread_unanswered(after, reviewer._trust_context(1), reviewer._answer_authors())

    @pytest.mark.parametrize("replies", [
        # Linked again after the reopen: an issue may track it now.
        (("see #12", MAINTAINER), ("persists", REVIEWER), ("see #13", MAINTAINER)),
        (("persists", REVIEWER), ("see #13", OUTSIDER)),
        # The reviewer's own escalation reply links it wherever it is.
        (("Tracked in #99 because this finding was disputed.", REVIEWER), ("persists", REVIEWER)),
    ])
    def test_a_link_still_keeps_a_reopened_thread_from_the_fix_check(
        self, replies: tuple[tuple[str, Actor], ...],
    ) -> None:
        persists = f"{_DEFECT_PERSISTS_MARKER} in the current PR:\n\n..."
        node = _node(replies=tuple((persists if body == "persists" else body, by) for body, by in replies))
        reviewer = _reviewer(_host([node]))
        assert not reviewer._is_fix_candidate(_thread(node), reviewer._trust_context(1))

    @pytest.mark.asyncio
    async def test_a_fixed_thread_the_pull_requests_author_linked_is_resolved(self) -> None:
        # An author that says an issue tracks the finding, then fixes it, must
        # not leave a thread no later run can close.
        host = _host([_node(replies=(("Tracked in #12", PR_AUTHOR),))])
        host.get_pr_diff.return_value = (
            "diff --git a/app/a.py b/app/a.py\n--- a/app/a.py\n+++ b/app/a.py\n"
            "@@ -1,2 +1,3 @@\n x = 1\n+y = x / 1 if x else 0\n z = 2\n"
        )
        host.get_pr_info.return_value = {"title": "Guard y", "body": ""}
        host.resolve_review_thread.return_value = True
        reviewer = _reviewer(host)
        answers = [
            QueryResult(response=json.dumps({"summary": "s", "findings": []}), usage=QueryUsage()),
            QueryResult(
                response=json.dumps({"verdicts": [{"id": 0, "verdict": "fixed", "reason": "x is checked"}]}),
                usage=QueryUsage(),
            ),
        ]
        with patch("answerable.review.query", new_callable=AsyncMock, side_effect=answers):
            review = await reviewer.review(1)
        assert [entry.thread.thread_id for entry in review.fixed] == ["PRRT_0"]
        out = reviewer.post_review(1, [], "S", diff=review.diff, fixed=review.fixed)
        assert [thread.thread_id for thread in out.resolved] == ["PRRT_0"]
        assert host.reply_to_review_comment.call_args.args[2].startswith(_AUTO_RESOLVED_MARKER)

    def test_a_maintainers_link_on_the_reviewers_resolved_thread_still_holds_a_nit(self) -> None:
        node = _node(body=OWN_NIT, resolved=True, resolved_by=PR_AUTHOR, replies=(("see #12", MAINTAINER),))
        host = _host([node])
        nit = _nit()
        result = _post(host, [nit])
        assert result.posted == [] and result.reopened == [] and result.skipped == [nit]
        host.reply_to_review_comment.assert_not_called()

    def test_a_maintainers_link_on_a_disputed_thread_does_not_stop_the_escalation(self) -> None:
        # The dispute answers the thread for the replies check; only the issue
        # the escalation files keeps the bug tracked, and a person's link holds
        # no bug in its place.
        node = _node(replies=(("see #12", MAINTAINER), ("Could not prove this defect: x is never 0.", MAINTAINER)))
        host = _host([node])
        bug = _bug()
        result = _post(host, [bug])
        host.create_issue.assert_called_once()
        assert result.disputed == [bug] and result.posted == [] and result.audited == []
        assert host.reply_to_review_comment.call_args.args[2].startswith("Tracked in #99")

    def test_a_persisting_bug_on_a_thread_only_a_maintainer_links_is_reopened(self) -> None:
        # The dedupe's persisting entry, re-checked at posting time.
        node = _node(resolved=True, resolved_by=PR_AUTHOR, replies=(("see #12", MAINTAINER),))
        host = _host([node])
        bug = _bug("Divide by zero when x is 0")
        persisting = PersistingFinding(finding=bug, thread=_thread(node), existing="T0", reason="same")
        result = _post(host, persisting=[persisting])
        assert result.reopened == [bug] and result.posted == [] and result.audited == []
        host.unresolve_review_thread.assert_called_once_with("PRRT_0")

    def test_a_persisting_bug_on_someone_elses_thread_a_maintainer_links_is_posted(self) -> None:
        # Not the reviewer's thread to reopen, and a person's link holds no
        # bug: posted as new by the re-check itself, and so is each finding
        # the entry held only because that thread was being reopened.
        node = _node(by=OUTSIDER, body="Careful: x / 0 raises.", replies=(("see #12", MAINTAINER),))
        host = _host([node])
        bug, other = _bug(), _bug("Unchecked divide when computing z", line=4)
        persisting = PersistingFinding(
            finding=bug, thread=_thread(node), existing="T0", reason="same", held=[other],
        )
        result = _post(host, persisting=[persisting], duplicates=[_dup(other, by=OUTSIDER, node=node)])
        assert result.posted == [bug, other] and result.reopened == [] and result.audited == []
        host.reply_to_review_comment.assert_not_called()

    def test_the_reviewers_own_tracked_reply_still_holds_the_bug(self) -> None:
        node = _node(resolved=True, resolved_by=PR_AUTHOR, replies=(("Tracked in #12", REVIEWER),))
        host = _host([node])
        bug = _bug()
        result = _post(host, [bug])
        assert result.posted == [] and result.reopened == [] and result.skipped == [bug]
        host.reply_to_review_comment.assert_not_called()


class TestTrackedInReplyHold:
    """Part (b') (X2): a "tracked in" reply by someone who can answer on the
    reviewer's own paired thread at the finding's place holds a finding of
    any severity, and keeps the resolved thread from being reopened, as in
    0.3.0.  Each clause that fails leaves the bug to be reopened or posted,
    and the hold audit posts it whichever step held it back.
    """

    PERSISTS = f"{_DEFECT_PERSISTS_MARKER} in the current PR:\n\n{OWN}"
    LINK = "Tracked in #12"
    LEAD = Actor("lead", False)

    def _linked(
        self, *replies: tuple[str, Actor] | tuple[str, Actor, Actor], path: str = "app/a.py", line: int = 2,
    ) -> dict[str, Any]:
        """The reviewer's own thread, resolved by a maintainer, with *replies*
        (body, author[, editor]) after its "defect persists" reply."""
        node = _node(resolved=True, resolved_by=MAINTAINER, path=path, line=line)
        for body, by, *editor in replies:
            node["comments"]["nodes"].append(comment_node(body, by=by, edited_by=editor[0] if editor else None))
        return node

    def _host(self, node: dict[str, Any]) -> MagicMock:
        return _host([node], push={PR_AUTHOR.login: True, self.LEAD.login: True})

    def _audit(self, host: MagicMock, node: dict[str, Any], **kwargs: Any) -> list[str]:
        """What the hold audit says of the bug when a step held it back on *node*."""
        reviewer = PRReviewer("owner/repo", code_host=host, verify_findings=False, **kwargs)
        audited = reviewer._audit_holds(1, [WithheldFinding(_bug(), "existing-thread")], [_thread(node)])
        return [a.reason for a in audited]

    @pytest.mark.parametrize("before", [(), ((PERSISTS, REVIEWER),)])
    def test_a_maintainers_link_after_the_reviewers_last_persists_holds_a_bug(
        self, before: tuple[tuple[str, Actor], ...],
    ) -> None:
        node = self._linked(*before, (self.LINK, MAINTAINER))
        host = self._host(node)
        bug = _bug()
        result = _post(host, [bug])
        assert (result.skipped, result.reopened, result.posted, result.audited) == ([bug], [], [], [])
        host.reply_to_review_comment.assert_not_called()
        host.unresolve_review_thread.assert_not_called()
        assert self._audit(self._host(node), node) == []

    @pytest.mark.parametrize("later", [
        ("Reopened: the issue does not cover it", OUTSIDER),  # takes nothing back: can't answer
        ("Thanks", MAINTAINER),
        ("Tracked in #13 as well", OUTSIDER),
    ])
    def test_a_later_reply_that_takes_nothing_back_leaves_the_link_holding(
        self, later: tuple[str, Actor],
    ) -> None:
        node = self._linked((self.PERSISTS, REVIEWER), (self.LINK, MAINTAINER), later)
        result = _post(self._host(node), [_bug()])
        assert len(result.skipped) == 1 and result.reopened == [] and result.posted == []

    def test_a_trusted_bots_link_holds_a_bug(self) -> None:
        node = self._linked((self.PERSISTS, REVIEWER), (self.LINK, ROBOT))
        host = self._host(node)
        reviewer = PRReviewer("owner/repo", code_host=host, verify_findings=False, trusted_bots="helper-bot")
        bug = _bug()
        result = reviewer.post_review(1, [bug], "S", diff=None)
        assert (result.skipped, result.reopened, result.audited) == ([bug], [], [])
        assert self._audit(self._host(node), node, trusted_bots="helper-bot") == []

    @pytest.mark.parametrize("replies", [
        pytest.param(((PERSISTS, REVIEWER), (LINK, PR_AUTHOR)), id="the-pr-author-with-write-access"),
        pytest.param(((PERSISTS, REVIEWER), (LINK, MAINTAINER, OUTSIDER)), id="edited-by-someone-else"),
        pytest.param(((PERSISTS, REVIEWER), (LINK, MAINTAINER, LEAD)), id="edited-by-another-writer"),
        pytest.param(((PERSISTS, REVIEWER), (LINK, ROBOT)), id="a-bot-not-in-trusted-bots"),
        pytest.param(((PERSISTS, REVIEWER), (LINK, OUTSIDER)), id="someone-without-write-access"),
        pytest.param(((LINK, MAINTAINER), (PERSISTS, REVIEWER)), id="before-the-latest-persists"),
        pytest.param(
            ((PERSISTS, REVIEWER), (LINK, MAINTAINER), (PERSISTS, REVIEWER)), id="before-a-second-persists",
        ),
        pytest.param(((PERSISTS, REVIEWER), ("See #12", MAINTAINER)), id="a-mention-see"),
        pytest.param(((PERSISTS, REVIEWER), ("Fixed by #12", MAINTAINER)), id="a-mention-fixed-by"),
        pytest.param(((PERSISTS, REVIEWER), ("issue #12", MAINTAINER)), id="a-mention-issue"),
        pytest.param(
            ((PERSISTS, REVIEWER), (LINK, MAINTAINER), ("Reopened: the issue is about something else", LEAD)),
            id="reopened-later-by-a-writer",
        ),
        pytest.param(
            ((PERSISTS, REVIEWER), (LINK, MAINTAINER), ("Reopened: I linked the wrong issue", MAINTAINER)),
            id="reopened-later-by-its-author",
        ),
        pytest.param(
            ((PERSISTS, REVIEWER), (LINK, MAINTAINER), ("Fixed in abc1234.", LEAD)), id="fixed-later-by-a-writer",
        ),
        pytest.param(
            ((PERSISTS, REVIEWER), (LINK, MAINTAINER), (f"{_DEFECT_PERSISTS_MARKER} in the current PR", LEAD)),
            id="a-writers-copy-of-persists-later",
        ),
        pytest.param(((PERSISTS, REVIEWER), ("> Tracked in #12", MAINTAINER)), id="quoted"),
    ])
    def test_a_link_that_fails_a_clause_holds_no_bug(
        self, replies: tuple[tuple[str, Actor] | tuple[str, Actor, Actor], ...],
    ) -> None:
        node = self._linked(*replies)
        host = self._host(node)
        bug = _bug()
        result = _post(host, [bug])
        assert (result.reopened, result.skipped, result.posted) == ([bug], [], [])
        assert host.reply_to_review_comment.call_args.args[2].startswith(_DEFECT_PERSISTS_MARKER)
        host.unresolve_review_thread.assert_called_once_with("PRRT_0")
        # Whichever step held it back, the audit posts it.
        assert self._audit(self._host(node), node) == ["not-gating"]

    def test_a_link_on_a_thread_in_another_file_holds_no_bug(self) -> None:
        node = self._linked((self.PERSISTS, REVIEWER), (self.LINK, MAINTAINER), path="app/b.py")
        host = self._host(node)
        bug = _bug()
        result = _post(host, [bug])
        assert (result.posted, result.reopened, result.skipped) == ([bug], [], [])
        host.reply_to_review_comment.assert_not_called()
        assert self._audit(self._host(node), node) == ["no-record"]

    @pytest.mark.parametrize("line", [8, 12, 22])
    def test_a_link_on_a_thread_more_than_five_lines_away_holds_no_bug(self, line: int) -> None:
        # Paired (within 20 lines) and so reopened, or not paired at all and
        # posted; never held by a link that is about another place.
        node = self._linked((self.PERSISTS, REVIEWER), (self.LINK, MAINTAINER), line=line)
        host = self._host(node)
        bug = _bug()
        result = _post(host, [bug])
        assert result.skipped == [] and result.audited == []
        assert (result.reopened, result.posted) == (([bug], []) if line - 2 <= 20 else ([], [bug]))
        assert self._audit(self._host(node), node) != []

    def test_a_link_holds_a_nit_and_a_suggestion_too(self) -> None:
        node = self._linked((self.PERSISTS, REVIEWER), (self.LINK, MAINTAINER))
        for severity in ("nit", "suggestion"):
            finding = _bug(severity=severity)
            result = _post(self._host(node), [finding])
            assert result.skipped == [finding] and result.posted == [] and result.audited == []


class TestReviewBodyHold:
    """_dedupe -> _overflow_holds: one of the reviewer's review bodies."""

    def _body(self, line: str) -> str:
        return f"Summary\n\n{_OVERFLOW_SENTINEL_OPEN}\n{line}\n{_OVERFLOW_SENTINEL_CLOSE}"

    def test_a_body_without_a_line_at_its_place_holds_nothing(self) -> None:
        host = _host([], bodies=["Summary only, no Additional findings."])
        nit = _nit()
        result = _post(host, duplicates=[_dup(nit, item="R0")])
        assert result.posted == [nit] and _reasons(result) == ["no-record"]

    def test_a_body_someone_else_wrote_holds_nothing(self) -> None:
        host = _host([], bodies=["Summary"])
        host.get_pr_reviews.side_effect = None
        host.get_pr_reviews.return_value = []
        nit = _nit()
        result = _post(host, duplicates=[_dup(nit, by=PR_AUTHOR, item="R0")])
        assert result.posted == [nit] and _reasons(result) == ["untrusted"]


class TestPersonHold:
    """_dedupe -> _person_with_push: an item by a person with push access."""

    @pytest.mark.parametrize(("by", "edited_by"), [
        (PR_AUTHOR, None),       # the pull request's author
        (OUTSIDER, None),        # any commenter, without push access
        (ROBOT, None),           # a bot
        (MAINTAINER, OUTSIDER),  # a maintainer's comment someone else edited
    ], ids=["pr-author", "commenter", "bot", "edited"])
    def test_an_untrusted_item_holds_no_blocking_nit(self, by: Actor, edited_by: Actor | None) -> None:
        host = _host([], push={ROBOT.login: True})
        nit = _nit()
        result = _post(host, duplicates=[_dup(nit, by=by, item="C0", edited_by=edited_by)])
        assert result.posted == [nit] and _reasons(result) == ["untrusted"]

    def test_a_maintainers_comment_holds_no_bug(self) -> None:
        host = _host([])
        bug = _bug()
        result = _post(host, duplicates=[_dup(bug, by=MAINTAINER, item="C0")])
        assert result.posted == [bug] and _reasons(result) == ["not-gating"]

    def test_a_maintainers_thread_at_another_place_holds_no_nit(self) -> None:
        node = _node(by=MAINTAINER, body="typo here", path="app/b.py")
        host = _host([node])
        nit = _nit()
        result = _post(host, duplicates=[_dup(nit, by=MAINTAINER, node=node)])
        assert result.posted == [nit] and _reasons(result) == ["elsewhere"]

    def test_an_item_whose_author_is_unknown_holds_nothing(self) -> None:
        host = _host([])
        nit = _nit()
        result = _post(host, duplicates=[_dup(nit, by=None, item="C0")])
        assert result.posted == [nit] and _reasons(result) == ["untrusted"]


class TestThreadStateSkips:
    """_categorize_by_thread_state: the title matcher's skip of the reviewer's own thread."""

    def test_an_own_root_not_shaped_like_a_finding_holds_nothing(self) -> None:
        # The replies check never asks for an answer to it.
        node = _node(body=f"**{TITLE}**\n\nx / 0 raises.")
        host = _host([node])
        bug = _bug()
        result = _post(host, [bug])
        assert result.posted == [bug] and _reasons(result) == ["no-record"]
        assert result.audited[0].step == "existing-thread"

    def test_a_nit_on_a_thread_the_reviewer_resolved_as_fixed_is_posted(self) -> None:
        node = _node(
            body=OWN_NIT, resolved=True, resolved_by=REVIEWER,
            replies=((f"{_AUTO_RESOLVED_MARKER}: fixed in abc.", REVIEWER),),
        )
        host = _host([node])
        nit = _nit()
        result = _post(host, [nit])
        assert result.posted == [nit] and _reasons(result) == ["not-gating"]
        assert result.skipped == []

    def test_a_defect_persists_reply_someone_else_wrote_does_not_make_an_outdated_thread_hold(self) -> None:
        node = _node(outdated=True, replies=((f"{_DEFECT_PERSISTS_MARKER} in the current PR", PR_AUTHOR),))
        host = _host([node])
        bug = _bug()
        result = _post(host, [bug])
        # Raised again on its own thread (a "defect persists" reply), never held back.
        assert result.reopened == [bug] and result.audited == []


def _own_root(severity: str) -> str:
    icon = "\u270f\ufe0f" if severity == "nit" else "\U0001f4a1"
    return f"{icon} **Typo in the error message**\n\nrecieve.\n\n{finding_marker(severity)}"


AUTO_REPLY = f"{_AUTO_RESOLVED_MARKER} in the current PR, so this thread was resolved.\n\nx"


def _closer_thread(closer: str, severity: str) -> dict[str, Any]:
    """A thread at line 12 with the title of the reviewer's own open thread
    at line 14: someone else's comment, or the reviewer's own thread that an
    earlier run resolved as fixed."""
    if closer == "resolved-twin":
        return _node(
            "PRRT_T0", _own_root(severity), line=12, comment_id=99, resolved=True,
            resolved_by=REVIEWER, replies=((AUTO_REPLY, REVIEWER),),
        )
    by = OUTSIDER if closer == "outsider" else PR_AUTHOR
    return _node(
        "PRRT_X", "**Typo in the error message**\n\nis this really a problem?",
        by=by, line=12, comment_id=102,
    )


class TestFixCheckResolves:
    """_claimed_thread_ids and _resolve_fixed_threads: a thread a finding of
    this run raises is never resolved as fixed, and one this run resolved as
    fixed holds nothing (row 23 of the backstop inventory)."""

    @pytest.mark.parametrize("closer", ["outsider", "pr-author", "resolved-twin"])
    def test_a_closer_thread_with_the_title_leaves_the_reviewers_thread_claimed(self, closer: str) -> None:
        # One-to-one pairing gives the finding the closer thread; the
        # reviewer's own open thread 2 lines away still raises it.
        own = _thread(_node("PRRT_T", _own_root("nit"), line=14, comment_id=101))
        other = _thread(_closer_thread(closer, "nit"))
        claimed = _reviewer(_host([]))._claimed_thread_ids([_nit(line=12)], [own, other])
        assert "PRRT_T" in claimed

    @pytest.mark.parametrize("severity", ["nit", "suggestion"])
    @pytest.mark.parametrize("closer", ["outsider", "pr-author", "resolved-twin"])
    def test_the_fix_check_never_resolves_the_thread_a_finding_raises_past_a_closer_one(
        self, closer: str, severity: str,
    ) -> None:
        nodes = [
            _node("PRRT_T", _own_root(severity), line=14, comment_id=101),
            _closer_thread(closer, severity),
        ]
        host = _host(nodes)
        host.resolve_review_thread.return_value = True
        host.reply_to_review_comment.return_value = True
        reviewer = _reviewer(host)
        finding = _bug("Typo in the error message", line=12, severity=severity)
        result = ReviewResult(findings=[finding])
        fixed = QueryResult(
            response=json.dumps({"verdicts": [
                {"id": 0, "verdict": "fixed", "reason": "The check is at line 13 now."},
            ]}),
            usage=QueryUsage(),
        )
        with patch("answerable.review.query", new_callable=AsyncMock, return_value=fixed) as query:
            _run(reviewer._check_fixed(1, result, "diff --git a/app/a.py b/app/a.py\n"))

        query.assert_not_awaited()  # no thread left to ask about
        assert result.fixed == []
        post = reviewer.post_review(1, result.findings, "S", diff=None, fixed=result.fixed)
        assert post.resolved == [] and post.skipped == [finding] and post.posted == []
        host.resolve_review_thread.assert_not_called()
        # Held by the reviewer's open thread, which still needs an answer.
        assert [t.thread_id for t in reviewer.find_unreplied_comments(1).inline] == ["PRRT_T"]

    @staticmethod
    def _twins() -> list[dict[str, Any]]:
        # Two of the reviewer's own open threads with one title, 8 lines
        # apart: the developer fixed the one at line 18.
        return [
            _node("PRRT_A", OWN, line=10, comment_id=101),
            _node("PRRT_B", OWN, line=18, comment_id=102),
        ]

    def test_finding_one_of_two_alike_open_threads_again_claims_only_that_one(self) -> None:
        threads = [_thread(node) for node in self._twins()]
        reviewer = _reviewer(_host(self._twins()))
        assert reviewer._claimed_thread_ids([_bug(line=10)], threads) == {"PRRT_A"}
        ctx = reviewer._trust_context(1)
        assert reviewer._claimed_thread_ids([_bug(line=10)], threads, ctx=ctx) == {"PRRT_A"}

    def test_the_fix_check_resolves_the_fixed_one_of_two_alike_open_threads(self) -> None:
        host = _host(self._twins())
        host.resolve_review_thread.return_value = True
        host.reply_to_review_comment.return_value = True
        reviewer = _reviewer(host)
        finding = _bug(line=10)
        result = ReviewResult(findings=[finding])
        fixed = QueryResult(
            response=json.dumps({"verdicts": [
                {"id": 0, "verdict": "fixed", "reason": "x is guarded at line 18 now."},
            ]}),
            usage=QueryUsage(),
        )
        with patch("answerable.review.query", new_callable=AsyncMock, return_value=fixed) as query:
            _run(reviewer._check_fixed(1, result, "diff --git a/app/a.py b/app/a.py\n"))

        query.assert_awaited_once()
        assert [f.thread.thread_id for f in result.fixed] == ["PRRT_B"]
        post = reviewer.post_review(1, result.findings, "S", diff=None, fixed=result.fixed)
        assert [t.thread_id for t in post.resolved] == ["PRRT_B"]
        host.resolve_review_thread.assert_called_once_with("PRRT_B")
        # Held by its own open thread, which still needs an answer.
        assert post.skipped == [finding] and post.posted == []

    def test_resolving_keeps_only_the_thread_a_finding_is_paired_with(self) -> None:
        nodes = self._twins()
        host = _host(nodes)
        host.resolve_review_thread.return_value = True
        host.reply_to_review_comment.return_value = True
        reviewer = _reviewer(host)
        threads = [_thread(node) for node in nodes]
        entries = [FixedThread(thread=_thread(node), reason="guarded") for node in nodes]
        resolved, _ = reviewer._resolve_fixed_threads(1, entries, threads, [_bug(line=10)])
        assert [t.thread_id for t in resolved] == ["PRRT_B"]

    @pytest.mark.parametrize("severity", ["nit", "suggestion"])
    def test_a_thread_this_run_resolved_as_fixed_holds_nothing(self, severity: str) -> None:
        node = _node("PRRT_T", _own_root(severity), line=14, comment_id=101)
        host = _host([node])
        host.resolve_review_thread.return_value = True
        host.reply_to_review_comment.return_value = True
        reviewer = _reviewer(host)
        thread = _thread(node)
        resolved, _ = reviewer._resolve_fixed_threads(
            1, [FixedThread(thread=_thread(node), reason="guarded")], [thread], [],
        )
        assert resolved == [thread] and thread.is_resolved

        finding = _bug("Typo in the error message", line=12, severity=severity)
        ctx = reviewer._trust_context(1)
        assert not reviewer._thread_gates(finding, thread, ctx)
        audited = reviewer._audit_holds(1, [WithheldFinding(finding, "existing-thread")], [thread])
        assert [(a.finding, a.reason) for a in audited] == [(finding, "not-gating")]


class TestTrackedAndEscalated:
    """_filter_tracked_findings, _escalate: held only by the issue this run found or filed."""

    def test_a_tracked_finding_no_issue_of_this_run_tracks_is_posted(self) -> None:
        host = _host([])
        reviewer = _reviewer(host)
        bug = _bug()
        audited = reviewer._audit_holds(1, [WithheldFinding(bug, "tracked")], [])
        assert [(a.finding, a.step, a.reason) for a in audited] == [(bug, "tracked", "no-record")]

    def test_an_escalated_finding_no_issue_of_this_run_tracks_is_posted(self) -> None:
        host = _host([])
        reviewer = _reviewer(host)
        bug = _bug()
        audited = reviewer._audit_holds(1, [WithheldFinding(bug, "escalated")], [])
        assert [a.reason for a in audited] == ["no-record"]

    def test_an_issue_the_pr_author_opened_tracks_nothing(self) -> None:
        host = _host([])
        host.list_open_issues.side_effect = None
        host.list_open_issues.return_value = [issue_record(
            5, f"{TITLE} in app/a.py", "app/a.py: unchecked divide computing y",
            by=written(PR_AUTHOR), labels=("ai-review",),
        )]
        bug = _bug()
        result = _post(host, [bug])
        assert result.posted == [bug] and result.filtered == []

    def test_a_restored_finding_an_open_issue_tracks_stays_held(self) -> None:
        # main's rule (D5): the issue carries the ai-review label and the
        # finding's title, and a maintainer opened it.
        host = _host([_node()])
        host.list_open_issues.side_effect = None
        host.list_open_issues.return_value = [issue_record(
            5, "AI Review: Leaked file handle", "app/b.py leaked handle on close",
            by=written(MAINTAINER), labels=("ai-review",),
        )]
        bug = _bug("Leaked file handle", file="app/b.py", line=40)
        result = _post(host, duplicates=[_dup(bug, node=_node())])
        assert result.posted == [] and result.audited == []

    def test_a_restored_finding_is_posted_when_the_issues_cannot_be_read(self) -> None:
        # A failed list holds nothing (S3, S7): the same issue as above, unread.
        host = _host([_node()])
        host.list_open_issues.side_effect = GitHubError("HTTP 502")
        bug = _bug("Leaked file handle", file="app/b.py", line=40)
        result = _post(host, duplicates=[_dup(bug, node=_node())])
        assert result.posted == [bug] and _reasons(result) == ["elsewhere"]

    def test_a_restored_finding_an_unlabelled_issue_names_is_posted(self) -> None:
        # Without the ai-review label and the finding's own title, a person's
        # issue tracks nothing (D5, main's label rule), so the hold has no
        # record and the bug is posted.
        host = _host([_node()])
        host.list_open_issues.side_effect = None
        host.list_open_issues.return_value = [issue_record(
            5, "Leaked file handle in app/b.py", "app/b.py leaked handle on close", by=written(MAINTAINER),
        )]
        bug = _bug("Leaked file handle", file="app/b.py", line=40)
        result = _post(host, duplicates=[_dup(bug, node=_node())])
        assert result.posted == [bug] and len(result.audited) == 1

    def test_a_finding_that_does_not_block_is_not_audited(self) -> None:
        host = _host([])
        reviewer = _reviewer(host, Settings().replace(fail_on="bug"))
        nit = _nit()
        assert reviewer._audit_holds(1, [WithheldFinding(nit, "tracked")], []) == []


# ------------------------------------------------------------------
# Defects found while inventorying: fixed at the source
# ------------------------------------------------------------------


class TestDedupeChoiceInAnotherFile:
    def test_a_disputed_match_in_another_file_is_not_escalated_there(self) -> None:
        # The dedupe session tied a bug in app/b.py to the reviewer's disputed
        # thread in app/a.py. Escalating would reply "Tracked in #99" on that
        # thread, which then counts as tracking a.py's own finding.
        node = _node(replies=(("Could not prove this defect: x is never 0.", MAINTAINER),))
        host = _host([node])
        bug = _bug("Leaked file handle", file="app/b.py", line=40)
        entry = DuplicateFinding(finding=bug, existing="T0", reason="same", thread=_thread(node))
        result = _post(host, disputed=[entry])
        host.create_issue.assert_not_called()
        host.reply_to_review_comment.assert_not_called()
        assert result.posted == [bug] and result.disputed == []

    def test_a_persisting_match_in_another_file_is_not_reopened_there(self) -> None:
        node = _node(resolved=True)
        host = _host([node])
        bug = _bug("Leaked file handle", file="app/b.py", line=40)
        persisting = PersistingFinding(finding=bug, thread=_thread(node), existing="T0", reason="same")
        result = _post(host, persisting=[persisting])
        host.reply_to_review_comment.assert_not_called()
        host.unresolve_review_thread.assert_not_called()
        assert result.posted == [bug] and result.reopened == []

    @pytest.mark.asyncio
    async def test_the_dedupe_does_not_reopen_a_thread_in_another_file(self) -> None:
        node = _node(resolved=True)
        host = _host([node])
        reviewer = _reviewer(host)
        bug = _bug("Leaked file handle", file="app/b.py", line=40)
        result = ReviewResult(findings=[bug])
        answer = {"duplicates": [{"id": 0, "existing": "T0", "reason": "same"}]}
        response = QueryResult(response=json.dumps(answer), usage=QueryUsage())
        with patch("answerable.review.query", new_callable=AsyncMock, return_value=response):
            await reviewer._dedupe(1, result)
        assert result.persisting == [] and result.disputed_matches == []
        # Held as a duplicate of the reviewer's own thread; the audit posts it.
        posted = reviewer.post_review(1, result.findings, "S", diff=None, duplicates=result.duplicates)
        assert posted.posted == [bug] and _reasons(posted) == ["elsewhere"]


# ------------------------------------------------------------------
# The honest cases hold as before
# ------------------------------------------------------------------


class TestHonestCases:
    def test_a_finding_on_the_reviewers_open_thread_is_never_posted_twice(self) -> None:
        host = _host([_node()])
        bug = _bug()
        result = _post(host, [bug])
        assert result.posted == [] and result.skipped == [bug] and result.audited == []
        host.post_pr_review.assert_not_called()

    def test_a_dedupe_match_to_the_reviewers_open_thread_holds(self) -> None:
        host = _host([_node()])
        bug = _bug("Division by zero when y is computed", line=4)
        result = _post(host, duplicates=[_dup(bug, node=_node())])
        assert result.posted == [] and result.audited == []
        host.post_pr_review.assert_not_called()

    def test_a_reworded_bug_on_the_reviewers_outdated_thread_it_raised_again_holds(self) -> None:
        node = _node(outdated=True, line=90, replies=(
            (f"{_DEFECT_PERSISTS_MARKER} in the current PR:\n\n\U0001f41b **Division by zero**\n\nx", REVIEWER),
        ))
        host = _host([node])
        bug = _bug("Division by zero", line=2)
        result = _post(host, duplicates=[_dup(bug, node=node)])
        assert result.posted == [] and result.audited == []

    def test_a_maintainers_duplicate_still_holds_a_nit(self) -> None:
        host = _host([])
        nit = _nit()
        result = _post(host, duplicates=[_dup(nit, by=MAINTAINER, item="C0")])
        assert result.posted == [] and result.audited == []
        host.post_pr_review.assert_not_called()

    def test_a_maintainers_thread_at_the_findings_place_holds_a_nit(self) -> None:
        node = _node(by=MAINTAINER, body="typo here")
        host = _host([node])
        nit = _nit()
        result = _post(host, duplicates=[_dup(nit, by=MAINTAINER, node=node)])
        assert result.posted == [] and result.audited == []

    def test_a_maintainers_link_at_the_findings_place_holds_a_nit(self) -> None:
        node = _node(
            by=OUTSIDER, body="Is this message right?", replies=(("Tracked in #12 for the wording.", MAINTAINER),),
        )
        host = _host([node])
        nit = _nit(line=5)
        result = _post(host, duplicates=[_dup(nit, by=OUTSIDER, node=node)])
        assert result.posted == [] and result.audited == []

    def test_a_maintainers_see_link_at_the_findings_place_holds_no_nit(self) -> None:
        # "See #12" is no holding link (main's rule): the nit is posted.
        node = _node(
            by=OUTSIDER, body="Is this message right?", replies=(("See #12 for the wording.", MAINTAINER),),
        )
        host = _host([node])
        nit = _nit(line=5)
        result = _post(host, duplicates=[_dup(nit, by=OUTSIDER, node=node)])
        assert result.posted == [nit]

    def test_the_reviewers_tracked_reply_holds_a_bug_at_its_place(self) -> None:
        # Part (c): the thread the reviewer's own escalation reply links holds
        # what is found again there, resolved or not.
        node = _node(resolved=True, resolved_by=PR_AUTHOR, replies=(
            ("Tracked in #12 \u2014 this finding was disputed on the thread and raised again "
             "on a later review, so it is now tracked as an issue.", REVIEWER),
        ))
        host = _host([node])
        bug = _bug()
        result = _post(host, [bug])
        assert result.skipped == [bug] and result.posted == [] and result.audited == []

    def test_a_tracked_escalation_issue_the_reviewer_opened_still_holds(self) -> None:
        bug = _bug()
        issue = {
            "number": 7, "title": f"AI Review: {TITLE}",
            "body": "## Review Finding (PR #1)\n\n- **File:** `app/a.py`\n- **Line:** 2\n",
            "labels": [{"name": "ai-review"}],
        }
        host = _host([], issues=[issue])
        host.list_open_issues.side_effect = None
        host.list_open_issues.return_value = [dataclasses.replace(
            _issue_record(issue), by=Authorship(author=REVIEWER, edited=False), title_by=REVIEWER,
        )]
        result = _post(host, [bug])
        assert result.filtered == [bug] and result.posted == [] and result.audited == []

    def test_an_escalated_finding_still_holds(self) -> None:
        node = _node(replies=(("Could not prove this defect: x is never 0.", MAINTAINER),))
        host = _host([node])
        bug = _bug()
        result = _post(host, [bug])
        assert result.disputed == [bug] and result.posted == [] and result.audited == []
        host.create_issue.assert_called_once()

    def test_a_reopened_thread_holds_the_second_finding_at_its_place(self) -> None:
        node = _node(resolved=True)
        host = _host([node])
        first, second = _bug(), _bug("Unchecked divide when computing y again", line=3)
        persisting = [
            PersistingFinding(finding=first, thread=_thread(node), existing="T0", reason="same"),
            PersistingFinding(finding=second, thread=_thread(node), existing="T0", reason="same"),
        ]
        result = _post(host, persisting=persisting)
        assert result.reopened == [first] and result.skipped == [second] and result.audited == []
        host.reply_to_review_comment.assert_called_once()

    def test_a_nit_on_a_thread_a_person_resolved_stays_held(self) -> None:
        node = _node(body=OWN_NIT, resolved=True, resolved_by=MAINTAINER)
        host = _host([node])
        nit = _nit()
        result = _post(host, [nit])
        assert result.skipped == [nit] and result.posted == [] and result.audited == []

    def test_carry_forward_on_an_unchanged_diff_still_holds(self) -> None:
        import test_carry as carry_tests

        settings = carry_tests._settings()
        host = carry_tests._host()
        held = ReviewFinding(
            file="a.py", line=2, severity="nit", title="Typo in the error message",
            description="d", fix_plan="f",
        )
        carry_tests._poster(host, settings).post_review(
            1, [carry_tests._finding()], "Summary", diff=carry_tests.DIFF, head_sha=carry_tests.SHA,
            complete=True, duplicates=[_dup(held, by=MAINTAINER, item="C0")],
        )
        reviews = carry_tests._posted_reviews(host)
        result, full = _run(carry_tests._run_review(carry_tests._host(reviews), settings))
        assert result.carried_forward is not None
        full.assert_not_awaited()


def _issue_record(issue: dict[str, Any]) -> Any:
    return issue_record(issue["number"], issue["title"], issue["body"], labels=("ai-review",))


def _run(coro: Any) -> Any:
    import asyncio

    return asyncio.run(coro)


# ------------------------------------------------------------------
# Dry run, run record and job summary
# ------------------------------------------------------------------


class TestReporting:
    def test_a_dry_run_counts_what_the_audit_would_post(self) -> None:
        host = _host([_node()])
        reviewer = _reviewer(host)
        bug = _bug("Leaked file handle", file="app/b.py", line=40)
        result = ReviewResult(findings=[], duplicates=[_dup(bug, node=_node())])
        audited = cli._dry_run_audit(reviewer, 1, result, [], set())
        assert [(a.finding, a.reason) for a in audited] == [(bug, "elsewhere")]

    def test_a_dry_run_counts_a_disputed_thread_that_would_escalate_as_holding(self) -> None:
        node = _node(replies=(("Could not prove this defect: x is never 0.", MAINTAINER),))
        host = _host([node])
        reviewer = _reviewer(host)
        bug = _bug()
        entry = DuplicateFinding(finding=bug, existing="T0", reason="same", thread=_thread(node))
        result = ReviewResult(findings=[])
        withheld = [WithheldFinding(bug, "existing-thread", entry)]
        assert cli._dry_run_audit(reviewer, 1, result, withheld, set()) == []

    def test_a_dry_run_counts_a_far_match_its_disputed_thread_would_escalate_as_escalated(
        self, capsys: pytest.CaptureFixture[str],
    ) -> None:
        # The dedupe ties a reworded bug 38 lines away to the reviewer's
        # disputed thread in its file. A real run escalates it there
        # (_escalate_matched, which asks for the same file, not the same
        # place) and passes; a dry run must say so too.
        node = _node(replies=(("Could not prove this defect: x is never 0.", MAINTAINER),))
        bug = _bug("Leaked file handle", line=40)
        entry = DuplicateFinding(finding=bug, existing="T0", reason="same", thread=_thread(node))
        real = _post(_host([node]), disputed=[entry])
        assert real.disputed == [bug] and real.posted == [] and real.audited == []
        result = ReviewResult(findings=[], disputed_matches=[entry], whole_diff=True)
        report = RunReport()
        with pytest.raises(SystemExit) as stop:
            cli._finish_dry_run(argparse.Namespace(pr=1), _reviewer(_host([node])), report, result, Settings())
        assert stop.value.code == 0 and report.blocking == 0 and report.hold_audit == {}
        assert "Posted by the hold audit" not in capsys.readouterr().out

    def test_a_dry_run_posts_a_disputed_match_whose_thread_no_longer_escalates_it(self) -> None:
        # Answered since the dedupe saw it, the far thread holds nothing at
        # the finding's place: a real run reposts the bug, and so does the
        # dry run's audit.  The answer is by someone who can answer (main's
        # rule: only their newest reply decides a dispute).
        node = _node(replies=(
            ("Could not prove this defect: x is never 0.", MAINTAINER), ("It is, see the test.", PR_AUTHOR),
        ))
        push = {PR_AUTHOR.login: True}
        bug = _bug("Leaked file handle", line=40)
        entry = DuplicateFinding(finding=bug, existing="T0", reason="same", thread=_thread(node))
        real = _post(_host([node], push=push), disputed=[entry])
        assert real.posted == [bug] and [a.finding for a in real.audited] == [bug]
        withheld = [WithheldFinding(bug, "escalated", entry)]
        audited = cli._dry_run_audit(_reviewer(_host([node], push=push)), 1, ReviewResult(), withheld, set())
        assert [(a.finding, a.reason) for a in audited] == [(bug, "elsewhere")]

    def test_a_dry_run_holds_a_disputed_match_a_reply_that_does_not_count_left_disputed(self) -> None:
        # A reply by someone who cannot answer does not end a writer's
        # dispute (main's rule): a real run escalates the bug, and the dry
        # run's audit holds it as escalated.
        node = _node(replies=(
            ("Could not prove this defect: x is never 0.", MAINTAINER), ("It is, see the test.", PR_AUTHOR),
        ))
        bug = _bug("Leaked file handle", line=40)
        entry = DuplicateFinding(finding=bug, existing="T0", reason="same", thread=_thread(node))
        real = _post(_host([node]), disputed=[entry])
        assert real.disputed == [bug] and real.posted == [] and real.audited == []
        withheld = [WithheldFinding(bug, "escalated", entry)]
        assert cli._dry_run_audit(_reviewer(_host([node])), 1, ReviewResult(), withheld, set()) == []

    def test_the_run_record_and_summary_say_why(self, caplog: pytest.LogCaptureFixture) -> None:
        host = _host([_node()])
        bug = _bug("Leaked file handle", file="app/b.py", line=40)
        with caplog.at_level(logging.INFO, logger="answerable"):
            result = _post(host, duplicates=[_dup(bug, node=_node())])
        assert REASONS["elsewhere"] in caplog.text
        report = RunReport()
        cli._note_hold_audit(result.audited, logging.getLogger("answerable.cli"), report)
        assert report.record()["hold_audit"] == {"elsewhere": 1}
        summary = report.summary_markdown()
        assert "Posted by the hold audit" in summary and "elsewhere" in summary
        assert "Leaked file handle" in summary

    def test_a_restored_finding_counts_toward_the_blocking_count(self) -> None:
        host = _host([_node()])
        bug = _bug("Leaked file handle", file="app/b.py", line=40)
        result = _post(host, duplicates=[_dup(bug, node=_node())])
        assert cli._blocking(Settings(), result.posted, result.reopened) == [bug]

    def test_restored_findings_go_through_max_findings_but_a_bug_never_does(self) -> None:
        host = _host([])
        nits = [_nit(f"Typo number {n} in the message", line=10 * n + 2) for n in range(3)]
        settings = Settings().replace(max_findings=1)
        result = _post(host, duplicates=[_dup(n, by=OUTSIDER, item="C0") for n in nits], settings=settings)
        assert len(result.posted) == 1 and len(result.capped) == 2
        assert len(result.audited) == 3

    def _capped_run(self, host: MagicMock) -> tuple[PostReviewResult, list[ReviewFinding]]:
        nits = [_nit(f"Typo number {n} in the message", line=10 * n + 2) for n in range(3)]
        settings = Settings().replace(max_findings=1)
        result = _post(host, duplicates=[_dup(n, by=OUTSIDER, item="C0") for n in nits], settings=settings)
        assert len(result.posted) == 1 and len(result.capped) == 2 and len(result.audited) == 3
        return result, nits

    def test_the_run_record_counts_only_restored_findings_that_were_posted(self, tmp_path: Any) -> None:
        # max-findings left two of the three restored nits out: they are
        # listed as capped, never as posted by the hold audit.
        import test_carry as carry_tests

        result, _ = self._capped_run(_host([]))
        code, record, _ = carry_tests._main(tmp_path, posted=result)
        assert code == 1
        assert record["hold_audit"] == {"untrusted": 1}

    def test_the_summary_lists_only_restored_findings_that_were_posted(self) -> None:
        result, _ = self._capped_run(_host([]))
        report = RunReport()
        log = logging.getLogger("answerable.cli")
        cli._note_capped(result.capped, log, report)
        cli._note_hold_audit(result.audited, log, report, capped=result.capped)
        assert report.hold_audit == {"untrusted": 1}
        assert [item.title for item in report.hold_audit_items] == [result.posted[0].title]
        summary = report.summary_markdown()
        assert "### Posted by the hold audit (1)" in summary

    def test_a_dry_run_lists_only_restored_findings_it_would_post(
        self, capsys: pytest.CaptureFixture[str],
    ) -> None:
        nits = [_nit(f"Typo number {n} in the message", line=10 * n + 2) for n in range(3)]
        settings = Settings().replace(max_findings=1)
        result = ReviewResult(
            findings=[], duplicates=[_dup(n, by=OUTSIDER, item="C0") for n in nits], whole_diff=True,
        )
        report = RunReport()
        with pytest.raises(SystemExit) as stop:
            cli._finish_dry_run(argparse.Namespace(pr=1), _reviewer(_host([]), settings), report, result, settings)
        assert stop.value.code == 1 and report.capped == 2
        assert report.hold_audit == {"untrusted": 1} and len(report.hold_audit_items) == 1
        out = capsys.readouterr().out
        assert "Posted by the hold audit (a step held it back): 1" in out
