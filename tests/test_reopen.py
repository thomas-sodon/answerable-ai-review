"""Resolved threads whose defect persists get a reply and are unresolved."""

from __future__ import annotations

import dataclasses
import json
import logging
import sys
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from hosts import trusted

from answerable import cli
from answerable.github import GitHubClient, GitHubError
from answerable.markers import _DEFECT_PERSISTS_MARKER
from answerable.review import (
    _OVERFLOW_SENTINEL_CLOSE,
    _OVERFLOW_SENTINEL_OPEN,
    DuplicateFinding,
    PersistingFinding,
    PostReviewResult,
    PRReviewer,
    ReviewFinding,
    ReviewResult,
    WithheldFinding,
    _overflow_fingerprint,
)
from answerable.sdk import QueryResult, QueryUsage
from answerable.settings import Settings
from answerable.shard import Unreviewed

# ------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------


def _node(
    thread_id: str, body: str, *, resolved: bool = True, outdated: bool = False,
    path: str = "app/a.py", comment_id: int = 100, author: str = "alice",
    replies: tuple[str | dict[str, Any], ...] = (),
) -> dict[str, Any]:
    """A thread node.  A reply given as a string has no author, so
    :func:`hosts.with_authors` gives it one (the reviewer for its own replies,
    else the maintainer); one made with :func:`_reply` is that person's.  A
    root by ``github-actions`` is the reviewer's."""
    root = {"databaseId": comment_id, "path": path, "body": body, "line": 2,
            "author": {"login": author}}
    return {
        "id": thread_id, "isResolved": resolved, "isOutdated": outdated,
        "comments": {"nodes": [root, *(r if isinstance(r, dict) else {"body": r} for r in replies)]},
    }


def _reply(body: str, login: str = "alice") -> dict[str, Any]:
    return {"body": body, "author": {"__typename": "User", "login": login}}


def _bug(title: str = "Division by zero", severity: str = "bug") -> ReviewFinding:
    return ReviewFinding(
        file="app/a.py", line=2, severity=severity, title=title,
        description="y divides by zero", fix_plan="guard x",
    )


def _host(nodes: list[dict[str, Any]], issues: list[dict[str, Any]] | None = None) -> MagicMock:
    host = MagicMock()
    host.get_pr_review_threads.return_value = nodes
    host.list_issues.return_value = issues or []
    host.get_pr_review_bodies.return_value = []
    host.get_pr_comment_bodies.return_value = []
    host.unresolve_review_thread.return_value = True
    # Everyone may write (0.3.0's get_permission "write"), through the bridge
    # from get_push_permission, which a test may still turn off.
    return trusted(host)


def _persisting(node: dict[str, Any], finding: ReviewFinding | None = None) -> PersistingFinding:
    (thread,) = PRReviewer._parse_review_threads([node])
    return PersistingFinding(
        finding=finding or _bug(), thread=thread,
        existing="T0 (review thread)", reason="same zero division",
    )


HUMAN = "Careful: x / 0 raises here."
# One of the reviewer's own findings.
OWN = "\U0001f41b **Unchecked divide when computing y**\n\nx / 0 raises."


# ------------------------------------------------------------------
# GitHubClient.unresolve_review_thread
# ------------------------------------------------------------------


class TestUnresolveReviewThread:
    def _client_run(self, stdout: str) -> tuple[GitHubClient, MagicMock]:
        client = GitHubClient(repo="owner/repo")
        result = MagicMock()
        result.stdout = stdout
        return client, MagicMock(return_value=result)

    def test_sends_unresolve_mutation(self) -> None:
        client, run = self._client_run(json.dumps(
            {"data": {"unresolveReviewThread": {"thread": {"id": "PRRT_1", "isResolved": False}}}},
        ))
        with patch.object(client, "_run", run):
            assert client.unresolve_review_thread("PRRT_1") is True
        cmd = run.call_args[0][0]
        assert cmd[:3] == ["gh", "api", "graphql"]
        assert any("unresolveReviewThread" in a for a in cmd)
        assert "threadId=PRRT_1" in cmd

    def test_graphql_errors_return_false(self, caplog: pytest.LogCaptureFixture) -> None:
        client, run = self._client_run(json.dumps({"data": None, "errors": [{"message": "nope"}]}))
        with patch.object(client, "_run", run), caplog.at_level(logging.WARNING):
            assert client.unresolve_review_thread("PRRT_1") is False
        assert "refused to unresolve" in caplog.text
        assert "contents: write" not in caplog.text

    def test_forbidden_names_the_missing_permission(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        client, run = self._client_run(json.dumps({
            "data": {"unresolveReviewThread": None},
            "errors": [{"type": "FORBIDDEN",
                        "message": "Resource not accessible by integration"}],
        }))
        with patch.object(client, "_run", run), caplog.at_level(logging.WARNING):
            assert client.unresolve_review_thread("PRRT_1") is False
        assert "needs contents: write" in caplog.text

    def test_forbidden_gh_exit_names_the_missing_permission(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        client = GitHubClient(repo="owner/repo")
        error = GitHubError("stderr: gh: Resource not accessible by integration")
        with (
            patch.object(client, "_run", side_effect=error),
            caplog.at_level(logging.WARNING),
        ):
            assert client.unresolve_review_thread("PRRT_1") is False
        assert "needs contents: write" in caplog.text

    def test_gh_failure_returns_false(self) -> None:
        client = GitHubClient(repo="owner/repo")
        with patch.object(client, "_run", side_effect=GitHubError("boom")):
            assert client.unresolve_review_thread("PRRT_1") is False

    def test_empty_thread_id_is_a_no_op(self) -> None:
        client = GitHubClient(repo="owner/repo")
        with patch.object(client, "_run") as run:
            assert client.unresolve_review_thread("") is False
        run.assert_not_called()


# ------------------------------------------------------------------
# Dedupe routing
# ------------------------------------------------------------------


async def _dedupe(
    nodes: list[dict[str, Any]], findings: list[ReviewFinding], duplicates: list[dict[str, Any]],
) -> ReviewResult:
    reviewer = PRReviewer(
        "owner/repo", code_host=_host(nodes), verify_findings=False,
    )
    result = ReviewResult(findings=list(findings))
    response = QueryResult(
        response=json.dumps({"duplicates": duplicates}), usage=QueryUsage(),
    )
    with patch("answerable.review.query", new_callable=AsyncMock, return_value=response):
        await reviewer._dedupe(1, result)
    return result


@pytest.mark.asyncio
async def test_bug_repeating_resolved_human_thread_is_posted() -> None:
    """Someone else's resolved thread is never reopened: a bug that lived only
    as a reply there would be gone once its author deleted the thread's root.
    The verified bug is posted as the reviewer's own comment instead."""
    result = await _dedupe(
        [_node("PRRT_h", HUMAN)], [_bug()],
        [{"id": 0, "existing": "T0", "reason": "same zero division"}],
    )
    assert result.persisting == []
    assert result.duplicates == []
    assert [f.title for f in result.findings] == ["Division by zero"]
    (reposted,) = result.reposted
    assert reposted.existing == "T0 (review thread on app/a.py:2 by @alice (resolved))"
    assert reposted.thread is not None and reposted.thread.thread_id == "PRRT_h"


@pytest.mark.asyncio
async def test_bug_repeating_the_reviewers_own_resolved_thread_is_persisting() -> None:
    result = await _dedupe(
        [_node("PRRT_own", OWN, author="github-actions")], [_bug()],
        [{"id": 0, "existing": "T0", "reason": "same zero division"}],
    )
    assert result.findings == []
    assert result.duplicates == []
    (pf,) = result.persisting
    assert pf.thread.thread_id == "PRRT_own"
    assert pf.existing == "T0 (review thread on app/a.py:2 by @answerable-reviewer[bot] (resolved))"
    assert pf.reason == "same zero division"


@pytest.mark.asyncio
@pytest.mark.parametrize("node", [
    # 0.3.0's rows, on the reviewer's own threads: still open, just a repeat;
    # or a writer's "Tracked in" there, which holds a bug by rule (b') (X2).
    _node("PRRT_open", OWN, resolved=False, author="github-actions"),
    _node("PRRT_issue", OWN, author="github-actions", replies=(_reply("Tracked in #12"),)),
])
async def test_open_or_issue_linked_threads_are_plain_duplicates(node: dict[str, Any]) -> None:
    result = await _dedupe(
        [node], [_bug()], [{"id": 0, "existing": "T0", "reason": "r"}],
    )
    assert result.persisting == []
    assert len(result.duplicates) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("node", [
    _node("PRRT_open", HUMAN, resolved=False),
    _node("PRRT_issue", HUMAN, replies=(_reply("Tracked in #12"),)),
])
async def test_someone_elses_open_or_writer_linked_thread_holds_no_bug(node: dict[str, Any]) -> None:
    """0.3.0's input for the test above, on a person's thread: it holds no bug
    (D7), and a writer's link holds one only on the reviewer's own thread (X2)."""
    result = await _dedupe(
        [node], [_bug()], [{"id": 0, "existing": "T0", "reason": "r"}],
    )
    assert (result.persisting, result.duplicates) == ([], [])
    assert [f.title for f in result.findings] == ["Division by zero"]


@pytest.mark.asyncio
async def test_issue_linked_threads_are_plain_duplicates() -> None:
    # The reviewer's own "Tracked in #N" reply: an issue tracks it.
    node = _node("PRRT_issue", HUMAN, replies=("Tracked in #12",))
    result = await _dedupe(
        [node], [_bug()], [{"id": 0, "existing": "T0", "reason": "r"}],
    )
    assert result.persisting == []
    assert len(result.duplicates) == 1
    assert result.findings == []


@pytest.mark.asyncio
async def test_a_maintainers_link_holds_only_a_nit() -> None:
    # A person's link holds a nit or suggestion back, never a bug: the issue
    # it names may be about anything (the hold audit's part (b)).
    node = _node("PRRT_issue", HUMAN, resolved=False, replies=("See #12",))
    result = await _dedupe(
        [node], [_bug()], [{"id": 0, "existing": "T0", "reason": "r"}],
    )
    assert result.persisting == [] and result.duplicates == []
    assert [f.title for f in result.findings] == ["Division by zero"]
    nit = await _dedupe(
        [node], [_bug(severity="nit")], [{"id": 0, "existing": "T0", "reason": "r"}],
    )
    assert nit.persisting == [] and len(nit.duplicates) == 1 and nit.findings == []


@pytest.mark.asyncio
@pytest.mark.parametrize("node", [
    _node("PRRT_open", HUMAN, resolved=False),
    _node("PRRT_h", HUMAN, resolved=False, outdated=True),
])
async def test_a_bug_repeating_someone_elses_open_thread_is_posted(node: dict[str, Any]) -> None:
    """Someone else's open thread never gates the merge, and its author can
    edit or delete it: the verified bug is posted, not dropped."""
    result = await _dedupe(
        [node], [_bug()], [{"id": 0, "existing": "T0", "reason": "r"}],
    )
    assert result.persisting == []
    assert result.duplicates == []
    assert [f.title for f in result.findings] == ["Division by zero"]
    (reposted,) = result.reposted
    assert reposted.thread is not None and reposted.thread.thread_id == node["id"]


@pytest.mark.asyncio
async def test_non_bug_repeating_resolved_thread_is_a_duplicate() -> None:
    result = await _dedupe(
        [_node("PRRT_h", HUMAN)], [_bug(severity="suggestion")],
        [{"id": 0, "existing": "T0", "reason": "r"}],
    )
    assert result.persisting == []
    assert len(result.duplicates) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("severity", ["nit", "suggestion"])
async def test_a_blocking_non_bug_repeating_a_resolved_thread_by_someone_without_push_is_posted(
    severity: str,
) -> None:
    """Not reopened, as a bug would be, and not held back either: its author
    can delete the thread once the run has passed (REFERENCE.md, Dedupe)."""
    host = _host([_node("PRRT_h", HUMAN)])
    host.get_push_permission.return_value = False
    reviewer = PRReviewer("owner/repo", code_host=host, verify_findings=False)
    finding = _bug(severity=severity)
    result = ReviewResult(findings=[finding])
    response = QueryResult(
        response=json.dumps({"duplicates": [{"id": 0, "existing": "T0", "reason": "r"}]}), usage=QueryUsage(),
    )
    with patch("answerable.review.query", new_callable=AsyncMock, return_value=response):
        await reviewer._dedupe(1, result)

    assert result.findings == [finding]
    assert result.duplicates == [] and result.persisting == []
    (reposted,) = result.reposted
    assert reposted.thread is not None and reposted.thread.thread_id == "PRRT_h"


@pytest.mark.asyncio
async def test_one_persisting_finding_per_thread() -> None:
    result = await _dedupe(
        [_node("PRRT_own", OWN, author="github-actions")], [_bug("Zero division"), _bug("Divides by zero")],
        [{"id": 0, "existing": "T0"}, {"id": 1, "existing": "T0"}],
    )
    assert [p.finding.title for p in result.persisting] == ["Zero division"]
    assert [d.finding.title for d in result.duplicates] == ["Divides by zero"]


@pytest.mark.asyncio
async def test_bug_repeating_the_reviewers_own_outdated_thread_is_persisting() -> None:
    # The title matcher misses (other words), the dedupe session ties them. An
    # open, outdated thread no longer gates, so dropping the bug as a plain
    # duplicate would let it pass both checks.
    node = _node("PRRT_own", OWN, resolved=False, outdated=True, author="github-actions")
    result = await _dedupe([node], [_bug()], [{"id": 0, "existing": "T0", "reason": "same zero division"}])
    assert result.findings == []
    assert result.duplicates == []
    (pf,) = result.persisting
    assert pf.thread.thread_id == "PRRT_own"


@pytest.mark.asyncio
@pytest.mark.parametrize("node", [
    _node("PRRT_own", OWN, resolved=False, author="github-actions"),  # open and current: it gates
    _node("PRRT_own", OWN, resolved=False, outdated=True, author="github-actions",
          replies=("Tracked in #12",)),  # an issue tracks it
    _node("PRRT_own", OWN, resolved=False, outdated=True, author="github-actions",
          replies=(_DEFECT_PERSISTS_MARKER + " in the current PR:\n\nsame",)),  # already said
])
async def test_other_open_threads_are_plain_duplicates(node: dict[str, Any]) -> None:
    result = await _dedupe([node], [_bug()], [{"id": 0, "existing": "T0", "reason": "r"}])
    assert result.persisting == []
    assert len(result.duplicates) == 1


@pytest.mark.asyncio
async def test_a_bug_repeating_an_outdated_thread_whose_last_reply_disputes_it_is_escalated() -> None:
    # The dispute answers the thread: replying there that a "previously
    # resolved" defect persists would demand another answer to a finding
    # someone already disputed, and fail the review.  Dropping it as a
    # duplicate would leave the dispute as the answer on every later run, so
    # posting escalates it, as when the title matcher ties it to the thread.
    node = _node("PRRT_own", OWN, resolved=False, outdated=True, author="github-actions",
                 replies=("Could not prove this defect: y is validated upstream.",))
    result = await _dedupe([node], [_bug()], [{"id": 0, "existing": "T0", "reason": "r"}])
    assert result.persisting == []
    assert result.duplicates == []
    assert result.findings == []
    (match,) = result.disputed_matches
    assert match.thread is not None and match.thread.thread_id == "PRRT_own"


def _disputed_since() -> tuple[PersistingFinding, MagicMock]:
    """A bug the dedupe session found persisting on the reviewer's own
    outdated thread, which someone disputed by posting time."""
    node = _node("PRRT_own", OWN, resolved=False, outdated=True, author="github-actions")
    disputed = _node("PRRT_own", OWN, resolved=False, outdated=True, author="github-actions",
                     replies=("Could not prove this defect.",))
    return _persisting(node), _host([disputed])


def test_persisting_on_an_outdated_thread_disputed_since_is_escalated() -> None:
    # As when the dedupe session sees the dispute: skipped, it would pass
    # with no issue filed, and the dispute would stay the thread's answer.
    pf, host = _disputed_since()
    host.create_issue.return_value = 99
    reviewer = PRReviewer("owner/repo", code_host=host)

    result = reviewer.post_review(1, [], "Summary", diff="", persisting=[pf])

    host.create_issue.assert_called_once()
    assert result.disputed == [pf.finding]
    assert (result.reopened, result.skipped) == ([], [])
    (pr, comment_id, body) = host.reply_to_review_comment.call_args[0]
    assert (pr, comment_id) == (1, 100)
    assert body.startswith("Tracked in #99")


def test_persisting_on_an_outdated_thread_disputed_since_whose_issue_cannot_be_filed_is_raised_again() -> None:
    pf, host = _disputed_since()
    host.create_issue.return_value = None
    reviewer = PRReviewer("owner/repo", code_host=host)

    result = reviewer.post_review(1, [], "Summary", diff="", persisting=[pf])

    assert result.reopened == [pf.finding]
    assert (result.disputed, result.skipped) == ([], [])
    body = host.reply_to_review_comment.call_args[0][2]
    assert body.startswith(_DEFECT_PERSISTS_MARKER)


def test_a_persisting_bug_on_a_thread_this_run_escalated_is_skipped() -> None:
    # The title matcher ties another finding of the run to the same thread,
    # which escalation links to an issue first: the thread is answered, and
    # no "defect persists" reply follows the "Tracked in #N" one.
    pf, host = _disputed_since()
    host.create_issue.return_value = 99
    reviewer = PRReviewer("owner/repo", code_host=host)
    again = _bug("Unchecked divide when computing y")

    result = reviewer.post_review(1, [again], "Summary", diff=None, persisting=[pf])

    host.create_issue.assert_called_once()
    host.reply_to_review_comment.assert_called_once()
    assert result.disputed == [again]
    assert result.skipped == [pf.finding]
    assert result.reopened == []


# ------------------------------------------------------------------
# Dedupe matches on a disputed thread
# ------------------------------------------------------------------

_DISPUTE = "Could not prove this defect: y is validated upstream."


def _disputed(*, outdated: bool = False, resolved: bool = False,
              replies: tuple[str, ...] = (_DISPUTE,)) -> dict[str, Any]:
    """The reviewer's own thread at app/a.py:2, whose last reply disputes it."""
    return _node("PRRT_own", OWN, resolved=resolved, outdated=outdated, author="github-actions",
                 replies=replies)


async def _dedupe_then_post(
    node: dict[str, Any], findings: list[ReviewFinding],
    fresh: list[dict[str, Any]] | None = None,
) -> tuple[ReviewResult, PostReviewResult, MagicMock]:
    """Dedupe *findings* (each a duplicate of T0), then post them; posting
    reads *fresh* threads when given."""
    host = _host([node])
    host.create_issue.return_value = 99
    reviewer = PRReviewer("owner/repo", code_host=host, verify_findings=False)
    result = ReviewResult(findings=list(findings))
    duplicates = [{"id": i, "existing": "T0", "reason": "same"} for i in range(len(findings))]
    response = QueryResult(response=json.dumps({"duplicates": duplicates}), usage=QueryUsage())
    with patch("answerable.review.query", new_callable=AsyncMock, return_value=response):
        await reviewer._dedupe(1, result)
    if fresh is not None:
        host.get_pr_review_threads.return_value = fresh
    posted = reviewer.post_review(
        1, result.findings, "S", diff=None, persisting=result.persisting,
        disputed_matches=result.disputed_matches,
    )
    return result, posted, host


@pytest.mark.asyncio
@pytest.mark.parametrize(("outdated", "finding"), [
    # Its own title, but further than 20 lines from a thread that is not
    # outdated: the title matcher (D6) leaves it to the dedupe session.
    (False, dataclasses.replace(_bug("Unchecked divide when computing y"), line=30)),
    # Reworded, on a thread that went outdated.
    (True, _bug()),
], ids=["same-title-out-of-window", "reworded-on-outdated"])
async def test_a_bug_the_dedupe_ties_to_a_disputed_thread_is_escalated(
    outdated: bool, finding: ReviewFinding,
) -> None:
    result, posted, host = await _dedupe_then_post(_disputed(outdated=outdated), [finding])

    assert result.duplicates == [] and result.persisting == [] and result.findings == []
    host.create_issue.assert_called_once()
    pr, comment_id, body = host.reply_to_review_comment.call_args[0]
    assert (pr, comment_id) == (1, 100)
    assert body.startswith("Tracked in #99")
    assert posted.disputed == [finding]
    assert (posted.posted, posted.reopened, posted.skipped) == ([], [], [])
    host.post_pr_review.assert_not_called()


@pytest.mark.asyncio
async def test_two_bugs_the_dedupe_ties_to_one_disputed_thread_are_escalated_once() -> None:
    first, second = _bug("Zero division"), _bug("Divides by zero")
    _result, posted, host = await _dedupe_then_post(_disputed(), [first, second])

    host.create_issue.assert_called_once()
    host.reply_to_review_comment.assert_called_once()
    assert posted.disputed == [first]
    assert posted.skipped == [second]
    host.post_pr_review.assert_not_called()


@pytest.mark.asyncio
async def test_a_nit_the_dedupe_ties_to_a_disputed_outdated_thread_is_a_duplicate() -> None:
    # Only a bug is raised again on an outdated thread, so only a bug is
    # escalated there, as on the title matcher's path.
    result = await _dedupe([_disputed(outdated=True)], [_bug(severity="nit")],
                           [{"id": 0, "existing": "T0"}])
    assert result.disputed_matches == []
    assert len(result.duplicates) == 1


@pytest.mark.asyncio
async def test_a_bug_tied_to_a_thread_disputed_by_someone_who_does_not_count_is_not_escalated() -> None:
    node = _disputed()
    node["comments"]["nodes"][1]["author"] = {"__typename": "Bot", "login": "remediator"}
    host = _host([node])
    reviewer = PRReviewer("owner/repo", code_host=host, verify_findings=False)
    result = ReviewResult(findings=[_bug()])
    response = QueryResult(response=json.dumps({"duplicates": [{"id": 0, "existing": "T0"}]}),
                           usage=QueryUsage())
    with patch("answerable.review.query", new_callable=AsyncMock, return_value=response):
        await reviewer._dedupe(1, result)
    assert result.disputed_matches == []
    assert len(result.duplicates) == 1


@pytest.mark.parametrize(("fresh", "outcome"), [
    ([], "posted"),  # the thread is gone: nothing holds the bug back
    ([_disputed(replies=(_DISPUTE, "Tracked in #12"))], "skipped"),  # an issue tracks it now
    ([_disputed(replies=(_DISPUTE, "Fair point, but see below."))], "skipped"),  # answered again
    ([_disputed(outdated=True, replies=(_DISPUTE, "Fair point."))], "reopened"),  # outdated, undisputed
    ([_disputed(resolved=True)], "reopened"),  # resolved since
], ids=["gone", "issue-linked", "answered", "outdated-answered", "resolved"])
@pytest.mark.asyncio
async def test_a_disputed_match_is_rechecked_at_posting_time(
    fresh: list[dict[str, Any]], outcome: str,
) -> None:
    finding = _bug()
    _result, posted, host = await _dedupe_then_post(_disputed(), [finding], fresh=fresh)

    host.create_issue.assert_not_called()
    assert posted.disputed == []
    assert getattr(posted, outcome) == [finding]
    if outcome == "reopened":
        (_pr, _comment_id, body) = host.reply_to_review_comment.call_args[0]
        assert body.startswith(_DEFECT_PERSISTS_MARKER)


def test_a_failed_escalation_still_records_the_ones_before_it() -> None:
    nodes = [_disputed(), _node("PRRT_two", OWN, resolved=False, author="github-actions",
                                comment_id=200, replies=(_DISPUTE,))]
    host = _host(nodes)
    host.create_issue.side_effect = [99, GitHubError("HTTP 502", status=502)]
    reviewer = PRReviewer("owner/repo", code_host=host)
    first, second = _bug("Zero division"), _bug("Divides by zero")
    matches = [
        DuplicateFinding(finding=finding, existing="T", reason="same", thread=thread)
        for finding, thread in zip((first, second), PRReviewer._parse_review_threads(nodes), strict=True)
    ]

    with pytest.raises(GitHubError):
        reviewer.post_review(1, [], "S", diff=None, disputed_matches=matches)

    assert reviewer.partly_posted is not None
    assert reviewer.partly_posted.disputed == [first]
    # A later call that posts everything leaves nothing partial behind.
    host.create_issue.side_effect = None
    host.create_issue.return_value = 100
    reviewer.post_review(1, [], "S", diff=None, disputed_matches=matches[1:])
    assert reviewer.partly_posted is None


def test_a_disputed_match_whose_issue_cannot_be_filed_is_skipped() -> None:
    # As on the title matcher's path: the thread still holds the finding.
    node = _disputed()
    host = _host([node])
    host.create_issue.return_value = None
    reviewer = PRReviewer("owner/repo", code_host=host)
    (thread,) = PRReviewer._parse_review_threads([node])
    finding = _bug()
    match = DuplicateFinding(finding=finding, existing="T0", reason="same", thread=thread)

    posted = reviewer.post_review(1, [], "S", diff=None, disputed_matches=[match])

    host.create_issue.assert_called_once()
    host.reply_to_review_comment.assert_not_called()
    assert (posted.disputed, posted.skipped) == ([], [finding])
    host.post_pr_review.assert_not_called()


def test_a_disputed_match_on_an_outdated_thread_whose_issue_cannot_be_filed_is_raised_again() -> None:
    # As on the title matcher's path: no issue tracks it, and a dispute of
    # the code as it was does not answer the bug in the code as it is.
    node = _disputed(outdated=True)
    host = _host([node])
    host.create_issue.return_value = None
    reviewer = PRReviewer("owner/repo", code_host=host)
    (thread,) = PRReviewer._parse_review_threads([node])
    finding = _bug()
    match = DuplicateFinding(finding=finding, existing="T0", reason="same", thread=thread)

    posted = reviewer.post_review(1, [], "S", diff=None, disputed_matches=[match])

    host.create_issue.assert_called_once()
    assert (posted.disputed, posted.skipped, posted.reopened) == ([], [], [finding])
    (_pr, comment_id, body) = host.reply_to_review_comment.call_args[0]
    assert comment_id == 100
    assert body.startswith(_DEFECT_PERSISTS_MARKER)
    host.unresolve_review_thread.assert_not_called()


@pytest.mark.parametrize(("outdated", "hold"), [(False, None), (True, "not-gating")], ids=["open", "outdated"])
def test_the_hold_audit_holds_a_failed_escalation_only_on_an_open_thread(outdated: bool, hold: str | None) -> None:
    # Rule (a) of the hold audit: the reviewer's own open thread at the
    # finding's place, whose root blocks, still gates the bug, so the audit
    # keeps the skipped bug held and posts nothing (``audited`` lists only
    # what it posts).  An outdated thread holds no bug, which is why the
    # posting step raises it again instead.
    node = _disputed(outdated=outdated)
    host = _host([node])
    host.create_issue.return_value = None
    reviewer = PRReviewer("owner/repo", code_host=host)
    (thread,) = PRReviewer._parse_review_threads([node])
    finding = _bug()
    match = DuplicateFinding(finding=finding, existing="T0", reason="same", thread=thread)

    posted = reviewer.post_review(1, [], "S", diff=None, disputed_matches=[match])

    assert posted.audited == []
    assert (posted.skipped, posted.reopened) == (([finding], []) if hold is None else ([], [finding]))
    (read,) = reviewer._parse_review_threads(host.get_pr_review_threads(1))  # with its authors
    ctx = reviewer._trust_context(1)
    assert reviewer._thread_hold(finding, read, ctx, frozenset(), escalating=False) == hold
    audited = reviewer._audit_holds(1, [WithheldFinding(finding, "existing-thread")], [read])
    assert [entry.reason for entry in audited] == ([] if hold is None else [hold])


@pytest.mark.asyncio
async def test_non_bug_repeating_an_outdated_thread_is_a_duplicate() -> None:
    node = _node("PRRT_own", OWN, resolved=False, outdated=True, author="github-actions")
    result = await _dedupe([node], [_bug(severity="nit")], [{"id": 0, "existing": "T0"}])
    assert result.persisting == []
    assert len(result.duplicates) == 1


def test_persisting_on_an_own_outdated_thread_gets_the_reply_and_stays_open() -> None:
    node = _node("PRRT_own", OWN, resolved=False, outdated=True, author="github-actions",
                 comment_id=777)
    host = _host([node])
    reviewer = PRReviewer("owner/repo", code_host=host)
    pf = _persisting(node)

    result = reviewer.post_review(1, [], "Summary", diff="", persisting=[pf])

    pr, comment_id, body = host.reply_to_review_comment.call_args[0]
    assert (pr, comment_id) == (1, 777)
    assert body.startswith(_DEFECT_PERSISTS_MARKER)
    host.unresolve_review_thread.assert_not_called()
    assert result.reopened == [pf.finding]
    # In replies mode the thread now needs an answer, as a bug.
    audit_host = _host([])
    audit_host.get_pr_review_threads.return_value = [{
        **node, "comments": {"nodes": [*node["comments"]["nodes"], {"body": body}]},
    }]
    audit = PRReviewer("owner/repo", code_host=audit_host, settings=Settings().replace(fail_on="bug"))
    assert [t.thread_id for t in audit.find_unreplied_comments(1).inline] == ["PRRT_own"]


def _overflow_body(finding: ReviewFinding) -> str:
    """A review body listing *finding* under *Additional findings*."""
    line = (
        f"- {_overflow_fingerprint(finding)} **{finding.file}:{finding.line}** "
        f"[{finding.severity}] — {finding.title}: {finding.description}"
    )
    return f"Summary.\n\n{_OVERFLOW_SENTINEL_OPEN}\n{line}\n{_OVERFLOW_SENTINEL_CLOSE}"


async def _dedupe_against_bodies(
    finding: ReviewFinding, existing_id: str, review_body: str = "Additional findings: zero division",
) -> ReviewResult:
    host = _host([])
    host.get_pr_review_bodies.return_value = [review_body]
    host.get_pr_comment_bodies.return_value = ["Division by zero — fixed in abc123"]
    reviewer = PRReviewer("owner/repo", code_host=host, verify_findings=False)
    result = ReviewResult(findings=[finding])
    response = QueryResult(
        response=json.dumps({"duplicates": [{"id": 0, "existing": existing_id}]}),
        usage=QueryUsage(),
    )
    with patch("answerable.review.query", new_callable=AsyncMock, return_value=response):
        await reviewer._dedupe(1, result)
    return result


@pytest.mark.asyncio
@pytest.mark.parametrize("existing_id", ["R0", "C0"])
async def test_bug_matching_summary_or_comment_is_still_posted(existing_id: str) -> None:
    """A review summary or conversation comment can't be reopened and isn't
    gated, so dropping a verified bug that repeats one would let a still-present
    defect pass the run.  It is kept and posted instead."""
    bug = _bug()
    result = await _dedupe_against_bodies(bug, existing_id)

    assert result.findings == [bug]
    assert result.duplicates == []
    assert result.persisting == []


@pytest.mark.asyncio
@pytest.mark.parametrize("existing_id", ["R0", "C0"])
async def test_non_bug_matching_summary_or_comment_is_dropped(existing_id: str) -> None:
    # The reviewer's own summary holds back a nit that fails the check only
    # through its *Additional findings* line for it, which the replies check
    # gates on; the comment is by a person with push access.
    nit = _bug(severity="nit")
    result = await _dedupe_against_bodies(nit, existing_id, _overflow_body(nit))

    assert result.findings == []
    assert len(result.duplicates) == 1
    assert result.persisting == []


@pytest.mark.asyncio
async def test_blocking_non_bug_matching_the_reviewers_summary_without_its_line_is_posted() -> None:
    """Nothing gates on the summary's words, so dropping a nit that fails the
    check because of them would let it pass both checks."""
    nit = _bug(severity="nit")
    result = await _dedupe_against_bodies(nit, "R0")

    assert result.findings == [nit]
    assert result.duplicates == []
    assert [r.existing for r in result.reposted] == ["R0 (review summary)"]


@pytest.mark.asyncio
async def test_a_blocking_nit_the_summary_only_mentions_is_posted_beside_another_line_in_its_file() -> None:
    """A blocking *Additional findings* line about another defect in the same
    file gates only on that defect: answering it would pass the replies check
    while the nit, dropped, was never posted or gated."""
    other = ReviewFinding(
        file="app/a.py", line=50, severity="nit", title="Unused import os",
        description="os is never used", fix_plan="drop it",
    )
    body = _overflow_body(other).replace("Summary.", "Summary. Also: y is a vague name in app/a.py.")
    nit = ReviewFinding(
        file="app/a.py", line=2, severity="nit", title="Rename y",
        description="y is a vague name", fix_plan="rename",
    )
    result = await _dedupe_against_bodies(nit, "R0", body)

    assert result.findings == [nit]
    assert result.duplicates == []
    assert [r.existing for r in result.reposted] == ["R0 (review summary)"]


@pytest.mark.asyncio
@pytest.mark.parametrize("title", ["Division by zero", "division BY zero", "Division by zero in ratio"])
async def test_a_blocking_nit_whose_line_moved_is_held_back_by_its_own_line(title: str) -> None:
    """The line listing the same finding (same title, or nearly) still gates
    on it after the code above it moved."""
    listed = dataclasses.replace(_bug(severity="nit"), line=40)
    nit = dataclasses.replace(_bug(title=title, severity="nit"), line=2)
    result = await _dedupe_against_bodies(nit, "R0", _overflow_body(listed))

    assert result.findings == []
    assert len(result.duplicates) == 1
    assert result.reposted == []


# ------------------------------------------------------------------
# post_review
# ------------------------------------------------------------------


def test_persisting_thread_gets_reply_and_is_unresolved() -> None:
    node = _node("PRRT_own", OWN, comment_id=555, author="github-actions")
    host = _host([node])
    reviewer = PRReviewer("owner/repo", code_host=host)
    pf = _persisting(node)

    result = reviewer.post_review(1, [], "Summary", diff="", persisting=[pf])

    host.reply_to_review_comment.assert_called_once()
    pr, comment_id, body = host.reply_to_review_comment.call_args[0]
    assert (pr, comment_id) == (1, 555)
    assert body.startswith(_DEFECT_PERSISTS_MARKER)
    assert "**Division by zero**" in body
    host.unresolve_review_thread.assert_called_once_with("PRRT_own")
    host.post_pr_review.assert_not_called()
    assert result.reopened == [pf.finding]
    assert result.posted == []


def test_persisting_alongside_new_findings() -> None:
    node = _node("PRRT_own", OWN, author="github-actions")
    host = _host([node])
    reviewer = PRReviewer("owner/repo", code_host=host)
    new = ReviewFinding(file="app/b.py", line=1, severity="bug", title="Other bug",
                        description="d", fix_plan="f")

    result = reviewer.post_review(1, [new], "S", diff=None, persisting=[_persisting(node)])

    host.unresolve_review_thread.assert_called_once_with("PRRT_own")
    host.post_pr_review.assert_called_once()
    assert result.posted == [new]
    assert len(result.reopened) == 1


def test_a_failed_review_still_records_the_reopened_thread() -> None:
    node = _node("PRRT_own", OWN, author="github-actions")
    host = _host([node])
    host.post_pr_review.side_effect = GitHubError("HTTP 502", status=502)
    reviewer = PRReviewer("owner/repo", code_host=host)
    new = ReviewFinding(file="app/b.py", line=1, severity="bug", title="Other bug",
                        description="d", fix_plan="f")
    pf = _persisting(node)

    with pytest.raises(GitHubError):
        reviewer.post_review(1, [new], "S", diff=None, persisting=[pf])

    host.reply_to_review_comment.assert_called_once()
    assert reviewer.partly_posted is not None
    assert (reviewer.partly_posted.posted, reviewer.partly_posted.reopened) == ([], [pf.finding])


@pytest.mark.parametrize(("fresh_nodes", "reason"), [
    ([_node("PRRT_h", HUMAN, replies=("Tracked in #40",))], "issue-linked now"),
    # 0.3.0's "already reopened" row, on the reviewer's own thread (D7: someone
    # else's open thread holds nothing; that copy is in the test below).
    ([_node("PRRT_own", OWN, resolved=False, author="github-actions")], "the reviewer's own, open"),
    # 0.3.0's "issue-linked now" row as a writer's link, on the reviewer's own
    # thread: rule (b') holds a bug (X2).  On someone else's thread, below, it holds none.
    ([_node("PRRT_own", OWN, author="github-actions", replies=(_reply("Tracked in #40"),))],
     "issue-linked by a writer on the reviewer's own thread"),
])
def test_persisting_rechecked_against_fresh_threads(
    fresh_nodes: list[dict[str, Any]], reason: str,
) -> None:
    """A thread that no longer needs reopening but still holds the bug back
    (one of the reviewer's own finding threads, or one an issue link tracks)
    keeps it from being posted."""
    pf = _persisting(_node(fresh_nodes[0]["id"], fresh_nodes[0]["comments"]["nodes"][0]["body"]))
    host = _host(fresh_nodes)
    reviewer = PRReviewer("owner/repo", code_host=host)

    result = reviewer.post_review(1, [], "S", diff="", persisting=[pf])

    host.reply_to_review_comment.assert_not_called()
    host.unresolve_review_thread.assert_not_called()
    host.post_pr_review.assert_not_called()
    assert result.reopened == []
    assert result.posted == []
    assert result.skipped == [pf.finding], reason


@pytest.mark.parametrize(("fresh_nodes", "reason"), [
    ([], "thread gone"),
    ([_node("PRRT_h", HUMAN)], "someone else's, still resolved: never reopened"),
    ([_node("PRRT_h", HUMAN, resolved=False)], "unresolved by someone"),
    ([_node("PRRT_h", HUMAN, resolved=False, replies=(_DEFECT_PERSISTS_MARKER + " in the current PR:\n\nx",))],
     "reopened by another run"),
    ([_node("PRRT_h", HUMAN, replies=("See #40",))], "issue-linked by a maintainer: holds no bug"),
    # 0.3.0's "issue-linked now" row: a writer's "Tracked in" on someone
    # else's thread holds no bug (rule (b') needs the reviewer's own thread; X2).
    ([_node("PRRT_h", HUMAN, replies=(_reply("Tracked in #40"),))],
     "issue-linked by a writer on someone else's thread"),
])
def test_a_persisting_bug_whose_thread_no_longer_holds_it_is_posted(
    fresh_nodes: list[dict[str, Any]], reason: str,
) -> None:
    """Someone else's thread holds a bug back only while this run reopens it:
    deleted, or open again, it gates nothing, so the bug is posted as new.
    A person's link on it holds no bug either (the hold audit's part (b))."""
    pf = _persisting(_node("PRRT_h", HUMAN))
    host = _host(fresh_nodes)
    reviewer = PRReviewer("owner/repo", code_host=host)

    result = reviewer.post_review(1, [], "S", diff="", persisting=[pf])

    host.reply_to_review_comment.assert_not_called()
    host.unresolve_review_thread.assert_not_called()
    host.post_pr_review.assert_called_once()
    assert result.reopened == []
    assert result.skipped == []
    assert result.posted == [pf.finding], reason
    assert len(cli._blocking(Settings(), result.posted, result.reopened)) == 1


@pytest.mark.parametrize(("issue", "tracks"), [
    ({"number": 7, "title": "AI Review: Division by zero", "body": "app/a.py divides by zero",
      "labels": [{"name": "ai-review"}]}, True),
    # Without the ai-review label, and titled other than the finding, an issue
    # tracks nothing (D5, P1: 0.3.0's label rule).
    ({"number": 7, "title": "Division by zero in app/a.py", "body": "app/a.py divides by zero"}, False),
])
def test_a_persisting_bug_whose_thread_no_longer_holds_it_is_still_filtered_if_tracked(
    issue: dict[str, Any], tracks: bool,
) -> None:
    pf = _persisting(_node("PRRT_h", HUMAN))
    host = _host([], issues=[issue])
    reviewer = PRReviewer("owner/repo", code_host=host)

    result = reviewer.post_review(1, [], "S", diff="", persisting=[pf])

    assert host.post_pr_review.called is not tracks
    assert result.posted == ([] if tracks else [pf.finding])
    assert result.filtered == ([pf.finding] if tracks else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("at_post", ["deleted", "unresolved"])
async def test_bugs_tied_to_a_thread_that_is_deleted_or_unresolved_before_posting_are_posted(
    at_post: str,
) -> None:
    """The dedupe ties two bugs to a resolved thread of the reviewer's whose
    root is not a finding, so it holds no bug back once open: one would
    reopen it, the other is its duplicate.  Deleted or unresolved before
    posting, the thread holds neither back, so both are posted and block."""
    resolved = _node("PRRT_h", "Heads up: dividing by zero on this line (fixed I think)", author="github-actions")
    fresh = [] if at_post == "deleted" else [
        _node("PRRT_h", resolved["comments"]["nodes"][0]["body"], resolved=False, author="github-actions"),
    ]
    host = MagicMock()
    # The dedupe reads the thread resolved; posting reads it again, changed.
    host.get_pr_review_threads.side_effect = [[resolved], fresh]
    host.list_issues.return_value = []
    host.get_pr_review_bodies.return_value = []
    host.get_pr_comment_bodies.return_value = []
    trusted(host)
    reviewer = PRReviewer("owner/repo", code_host=host, verify_findings=False)
    first, second = _bug(), _bug("Unhandled ZeroDivisionError on bad input")
    result = ReviewResult(findings=[first, second])
    response = QueryResult(response=json.dumps({"duplicates": [
        {"id": 0, "existing": "T0", "reason": "same"}, {"id": 1, "existing": "T0", "reason": "same"},
    ]}), usage=QueryUsage())
    with patch("answerable.review.query", new_callable=AsyncMock, return_value=response):
        await reviewer._dedupe(1, result)
    assert [p.finding for p in result.persisting] == [first]
    assert [d.finding for d in result.duplicates] == [second]

    posted = reviewer.post_review(1, result.findings, "S", diff=None, persisting=result.persisting)

    assert posted.posted == [first, second]
    assert posted.skipped == []
    assert len(cli._blocking(Settings(), posted.posted, posted.reopened)) == 2
    host.reply_to_review_comment.assert_not_called()


@pytest.mark.asyncio
async def test_a_duplicate_of_a_reopened_thread_stays_a_duplicate_when_it_is_reopened() -> None:
    node = _node("PRRT_own", OWN, author="github-actions")
    host = _host([node])
    reviewer = PRReviewer("owner/repo", code_host=host, verify_findings=False)
    first, second = _bug(), _bug("Unhandled ZeroDivisionError on bad input")
    result = ReviewResult(findings=[first, second])
    response = QueryResult(response=json.dumps({"duplicates": [
        {"id": 0, "existing": "T0", "reason": "same"}, {"id": 1, "existing": "T0", "reason": "same"},
    ]}), usage=QueryUsage())
    with patch("answerable.review.query", new_callable=AsyncMock, return_value=response):
        await reviewer._dedupe(1, result)

    posted = reviewer.post_review(1, result.findings, "S", diff=None, persisting=result.persisting)

    assert posted.reopened == [first]
    assert posted.posted == []
    host.post_pr_review.assert_not_called()


@pytest.mark.parametrize("fresh_nodes", [
    [], [_node("PRRT_h", HUMAN, resolved=False, author="stranger")],
])
@pytest.mark.parametrize("tracked", [False, True])
def test_persisting_whose_thread_holds_nothing_back_any_more_is_posted(
    fresh_nodes: list[dict[str, Any]], tracked: bool,
) -> None:
    """It was deleted, or unresolved by someone who can't answer, during the review."""
    issue = {"number": 7, "title": "AI Review: Division by zero",
             "body": "app/a.py divides by zero", "labels": [{"name": "ai-review"}]}
    host = _host(fresh_nodes, issues=[issue] if tracked else [])
    host.get_permission.side_effect = lambda login: "none" if login == "stranger" else "write"
    pf = _persisting(_node("PRRT_h", HUMAN, author="stranger"))

    result = PRReviewer("owner/repo", code_host=host).post_review(1, [], "S", persisting=[pf])

    assert result.posted == ([] if tracked else [pf.finding])
    assert result.filtered == ([pf.finding] if tracked else [])
    assert (result.skipped, result.reopened) == ([], [])
    assert host.post_pr_review.called is not tracked


def test_persisting_tracked_by_open_issue_is_filtered() -> None:
    node = _node("PRRT_own", OWN, author="github-actions")
    issue = {"number": 7, "title": "AI Review: Division by zero",
             "body": "app/a.py divides by zero", "labels": [{"name": "ai-review"}]}
    host = _host([node], issues=[issue])
    reviewer = PRReviewer("owner/repo", code_host=host)
    pf = _persisting(node)

    result = reviewer.post_review(1, [], "S", diff="", persisting=[pf])

    host.unresolve_review_thread.assert_not_called()
    assert result.filtered == [pf.finding]
    assert result.reopened == []


def test_one_reply_per_thread_across_both_paths() -> None:
    """The title matcher and the dedupe session can both pick the same
    resolved thread; it gets one reply and one unresolve."""
    own = PRReviewer._format_finding_body(_bug())
    node = _node("PRRT_own", own, author="github-actions")
    host = _host([node])
    reviewer = PRReviewer("owner/repo", code_host=host)
    other = _bug("Zero divisor unchecked")

    result = reviewer.post_review(
        1, [_bug()], "S", diff=None, persisting=[_persisting(node, other)],
    )

    host.reply_to_review_comment.assert_called_once()
    host.unresolve_review_thread.assert_called_once_with("PRRT_own")
    assert [f.title for f in result.reopened] == ["Division by zero"]
    assert other in result.skipped


@pytest.mark.parametrize(("replied", "unresolved"), [(True, False), (False, True)])
def test_bug_is_posted_when_its_thread_cannot_be_reopened(
    replied: bool, unresolved: bool, caplog: pytest.LogCaptureFixture,
) -> None:
    """The reply check would take such a thread for answered."""
    node = _node("PRRT_own", OWN, author="github-actions")
    host = _host([node])
    host.reply_to_review_comment.return_value = replied
    host.unresolve_review_thread.return_value = unresolved
    reviewer = PRReviewer("owner/repo", code_host=host)
    pf = _persisting(node)

    with caplog.at_level(logging.WARNING, logger="answerable"):
        result = reviewer.post_review(1, [], "S", persisting=[pf])

    host.reply_to_review_comment.assert_called_once()
    assert (result.reopened, result.posted) == ([], [pf.finding])
    (comment,) = host.post_pr_review.call_args[0][1]["comments"]
    assert comment["line"] == 2
    assert ("could not unresolve" in caplog.text) is not unresolved


@pytest.mark.parametrize(("replied", "unresolved"), [(True, False), (False, True)])
def test_bug_on_someone_elses_resolved_thread_is_posted_without_reopening_it(
    replied: bool, unresolved: bool, caplog: pytest.LogCaptureFixture,
) -> None:
    """0.3.0's input for the test above, on a person's thread: never reopened
    (D7), so nothing is replied or unresolved, and the bug is posted."""
    node = _node("PRRT_h", HUMAN)
    host = _host([node])
    host.reply_to_review_comment.return_value = replied
    host.unresolve_review_thread.return_value = unresolved
    reviewer = PRReviewer("owner/repo", code_host=host)
    pf = _persisting(node)

    with caplog.at_level(logging.WARNING, logger="answerable"):
        result = reviewer.post_review(1, [], "S", persisting=[pf])

    host.reply_to_review_comment.assert_not_called()
    host.unresolve_review_thread.assert_not_called()
    assert (result.reopened, result.posted) == ([], [pf.finding])
    (comment,) = host.post_pr_review.call_args[0][1]["comments"]
    assert comment["line"] == 2
    assert "could not unresolve" not in caplog.text


class _LiveHost:
    """Holds threads like GitHub does, so the reply check can read them back.
    Only alice has write access."""

    def __init__(self, nodes: list[dict[str, Any]]) -> None:
        self.nodes = nodes
        self.mock = _host(nodes)
        self.mock.post_pr_review.side_effect = self._post
        self.mock.unresolve_review_thread.side_effect = self._unresolve
        self.mock.reply_to_review_comment.side_effect = self._reply
        self.mock.get_permission.side_effect = lambda login: "write" if login == "alice" else "read"

    def _reply(self, _pr: int, comment_id: int, body: str) -> bool:
        for node in self.nodes:
            comments = node["comments"]["nodes"]
            if comments[0]["databaseId"] == comment_id:
                comments.append({"body": body, "author": {"login": "github-actions"}})
        return True

    def _post(self, _pr: int, payload: dict[str, Any]) -> None:
        for c in payload["comments"]:
            node = _node(f"N{len(self.nodes)}", c["body"], resolved=False, path=c["path"],
                         author="github-actions")
            node["comments"]["nodes"][0]["line"] = c["line"]
            self.nodes.append(node)

    def _unresolve(self, thread_id: str) -> bool:
        for node in self.nodes:
            if node["id"] == thread_id:
                node["isResolved"] = False
        return True


@pytest.mark.parametrize("by_title", [True, False])
def test_bug_on_a_resolved_outdated_thread_reopens_it(by_title: bool) -> None:
    """The reply check counts outdated threads, so the thread itself holds the
    bug, whether the title or the dedupe session matched it.  (The reviewer's
    own thread; its root has other words when the dedupe session ties it.)"""
    body = PRReviewer._format_finding_body(_bug()) if by_title else OWN
    node = _node("PRRT_old", body, outdated=True, author="github-actions")
    live = _LiveHost([node])
    reviewer = PRReviewer("owner/repo", code_host=live.mock)
    bug = _bug()
    findings = [bug] if by_title else []
    persisting = [] if by_title else [_persisting(node, bug)]

    result = reviewer.post_review(1, findings, "S", persisting=persisting)

    assert (result.posted, result.reopened) == ([], [bug])
    report = reviewer.find_unreplied_comments(1)
    assert [t.thread_id for t in report.inline] == ["PRRT_old"]
    assert "found it again" in report.inline_notes["PRRT_old"]
    node["comments"]["nodes"].append(_reply("Fixed in abc1234."))
    assert reviewer.find_unreplied_comments(1).inline == []


@pytest.mark.parametrize("by_title", [True, False])
def test_bug_on_someone_elses_resolved_outdated_thread_is_posted(by_title: bool) -> None:
    """0.3.0's input for the test above, on a person's thread: it is never
    reopened (D7), so the bug is posted as the reviewer's own comment, and
    that new thread is what needs an answer."""
    body = PRReviewer._format_finding_body(_bug()) if by_title else HUMAN
    # Resolved by alice, who can answer: the old thread needs no answer.
    node = _resolved_by_alice(_node("PRRT_old", body, outdated=True))
    live = _LiveHost([node])
    reviewer = PRReviewer("owner/repo", code_host=live.mock)
    bug = _bug()
    findings = [bug] if by_title else []
    persisting = [] if by_title else [_persisting(node, bug)]

    result = reviewer.post_review(1, findings, "S", persisting=persisting)

    assert (result.posted, result.reopened) == ([bug], [])
    live.mock.reply_to_review_comment.assert_not_called()
    live.mock.unresolve_review_thread.assert_not_called()
    report = reviewer.find_unreplied_comments(1)
    assert [t.thread_id for t in report.inline] == ["N1"]


@pytest.mark.asyncio
async def test_dedupe_reopens_a_resolved_outdated_thread_for_a_bug() -> None:
    node = _node("PRRT_own", OWN, outdated=True, author="github-actions")
    cited = [{"id": 0, "existing": "T0", "reason": "r"}]
    result = await _dedupe([node], [_bug()], cited)
    assert (result.findings, len(result.persisting), result.duplicates) == ([], 1, [])
    result = await _dedupe([node], [_bug(severity="nit")], cited)
    assert (result.findings, len(result.duplicates)) == ([], 1)


@pytest.mark.asyncio
async def test_dedupe_posts_a_bug_repeating_someone_elses_resolved_outdated_thread() -> None:
    """0.3.0's input for the test above: a person's thread is never reopened
    (D7), so the bug is posted; it still holds a nit back (rule (b))."""
    node = _node("PRRT_h", HUMAN, outdated=True)
    cited = [{"id": 0, "existing": "T0", "reason": "r"}]
    result = await _dedupe([node], [_bug()], cited)
    assert (result.findings, result.persisting, result.duplicates) == ([_bug()], [], [])
    result = await _dedupe([node], [_bug(severity="nit")], cited)
    assert (result.findings, len(result.duplicates)) == ([], 1)


@pytest.mark.asyncio
async def test_dedupe_judges_the_second_place_of_a_title() -> None:
    """One thread stands for one finding: the other goes to the session, and is
    posted unless that calls it a repeat."""
    node = _node("T", PRReviewer._format_finding_body(_bug()), resolved=False, replies=("ok",),
                 author="github-actions")
    first, second = _bug(), _bug()
    second.line = 15
    result = await _dedupe([node], [first, second], [])
    assert result.findings == [first, second]
    host = _host([node])
    posted = PRReviewer("owner/repo", code_host=host).post_review(1, result.findings, "S")
    assert (posted.posted, posted.skipped) == ([second], [first])
    # The session saw only the second, as finding 0.
    result = await _dedupe([node], [first, second], [{"id": 0, "existing": "T0"}])
    assert result.findings == [first]
    assert [d.finding for d in result.duplicates] == [second]


@pytest.mark.asyncio
async def test_dedupe_pairs_no_finding_with_someone_elses_thread() -> None:
    """0.3.0's input for the test above, on a person's thread: it is not
    paired with either finding (D6/D7), so both are posted."""
    node = _node("T", PRReviewer._format_finding_body(_bug()), resolved=False, replies=("ok",))
    first, second = _bug(), _bug()
    second.line = 15
    result = await _dedupe([node], [first, second], [])
    assert result.findings == [first, second]
    host = _host([node])
    posted = PRReviewer("owner/repo", code_host=host).post_review(1, result.findings, "S")
    assert (posted.posted, posted.skipped) == ([first, second], [])


def test_a_thread_taken_by_a_tracked_finding_holds_back_no_other() -> None:
    node = _node("T", PRReviewer._format_finding_body(_bug()), resolved=False, replies=("ok",),
                 author="github-actions")
    host = _host([node])
    reviewer = PRReviewer("owner/repo", code_host=host)
    first, second = _bug(), _bug()
    second.line = 15
    with patch.object(reviewer, "_filter_tracked_findings",
                      side_effect=lambda fs, _pr=None: [f for f in fs if f is not first]):
        result = reviewer.post_review(1, [first, second], "S")
    assert (result.posted, result.filtered) == ([second], [first])


def test_a_hold_on_someone_elses_thread_with_no_record_is_posted() -> None:
    """0.3.0's input for the test above, on a person's thread.  That thread
    holds nothing (D7), and the stubbed tracking filter names no issue, so the
    hold audit finds no record for the first finding and posts it too (P4)."""
    node = _node("T", PRReviewer._format_finding_body(_bug()), resolved=False, replies=("ok",))
    host = _host([node])
    reviewer = PRReviewer("owner/repo", code_host=host)
    first, second = _bug(), _bug()
    second.line = 15
    with patch.object(reviewer, "_filter_tracked_findings",
                      side_effect=lambda fs, _pr=None: [f for f in fs if f is not first]):
        result = reviewer.post_review(1, [first, second], "S")
    assert sorted(f.line for f in result.posted) == [2, 15]
    assert result.filtered == []
    assert [(a.finding, a.step, a.reason) for a in result.audited] == [(first, "tracked", "no-record")]


# ------------------------------------------------------------------
# A bug the verifier revised down
# ------------------------------------------------------------------


def _revised_bug() -> ReviewFinding:
    """Reported as a bug, kept by the verifier as a suggestion: the gate judges
    it by the higher of the two (gate_severity), so it still blocks as a bug."""
    return dataclasses.replace(_bug(severity="suggestion"), reported_severity="bug")


@pytest.mark.asyncio
@pytest.mark.parametrize("node", [
    _node("PRRT_own", OWN, author="github-actions"),  # the reviewer's own resolved thread
    _node("PRRT_own", OWN, resolved=False, outdated=True, author="github-actions"),
])
async def test_revised_down_bug_repeating_a_thread_is_persisting(node: dict[str, Any]) -> None:
    finding = _revised_bug()
    result = await _dedupe([node], [finding], [{"id": 0, "existing": "T0", "reason": "r"}])

    assert result.duplicates == []
    assert [p.finding for p in result.persisting] == [finding]


@pytest.mark.asyncio
@pytest.mark.parametrize("existing_id", ["R0", "C0"])
async def test_revised_down_bug_matching_summary_or_comment_is_still_posted(
    existing_id: str,
) -> None:
    finding = _revised_bug()
    result = await _dedupe_against_bodies(finding, existing_id)

    assert result.findings == [finding]
    assert result.duplicates == []


@pytest.mark.parametrize(("node", "unresolves"), [
    # The reviewer's own resolved thread, matched by title.
    (_node("PRRT_t", PRReviewer._format_finding_body(_bug()), author="github-actions"), True),
    # The reviewer's own open thread on code that changed since.
    (_node("PRRT_t", PRReviewer._format_finding_body(_bug()), resolved=False, outdated=True,
           author="github-actions"), False),
])
def test_revised_down_bug_matching_a_thread_by_title_reopens_it(
    node: dict[str, Any], unresolves: bool,
) -> None:
    host = _host([node])
    reviewer = PRReviewer("owner/repo", code_host=host)
    finding = _revised_bug()

    result = reviewer.post_review(1, [finding], "S", diff=None)

    assert result.reopened == [finding]
    assert result.skipped == []
    host.reply_to_review_comment.assert_called_once()
    assert host.unresolve_review_thread.called is unresolves


@pytest.mark.parametrize("finding", [_bug(), _revised_bug()], ids=["bug", "revised-down-bug"])
def test_a_bug_matching_someone_elses_resolved_thread_by_title_is_posted(finding: ReviewFinding) -> None:
    """Someone else's resolved thread, shaped like the reviewer's finding, is
    not reopened: the bug is posted as the reviewer's own comment."""
    host = _host([_node("PRRT_t", PRReviewer._format_finding_body(_bug()))])
    reviewer = PRReviewer("owner/repo", code_host=host)

    result = reviewer.post_review(1, [finding], "S", diff=None)

    assert result.posted == [finding]
    assert result.reopened == []
    host.reply_to_review_comment.assert_not_called()
    host.unresolve_review_thread.assert_not_called()
    host.post_pr_review.assert_called_once()


def test_revised_down_bug_persisting_is_reopened_after_the_recheck() -> None:
    node = _node("PRRT_own", OWN, author="github-actions")
    host = _host([node])
    reviewer = PRReviewer("owner/repo", code_host=host)
    pf = _persisting(node, _revised_bug())

    result = reviewer.post_review(1, [], "S", diff="", persisting=[pf])

    assert result.reopened == [pf.finding]
    host.unresolve_review_thread.assert_called_once_with("PRRT_own")


# ------------------------------------------------------------------
# Reply-coverage gate
# ------------------------------------------------------------------


PERSIST_REPLY = f"{_DEFECT_PERSISTS_MARKER} in the current PR:\n\n\U0001f41b **X**"


def _resolved_by_alice(node: dict[str, Any]) -> dict[str, Any]:
    """*node*, resolved by alice (who can answer on a :class:`_LiveHost`)."""
    return {**node, "isResolved": True, "resolvedBy": {"__typename": "User", "login": "alice"}}


_X = "\U0001f41b **X**"


@pytest.mark.parametrize(("node", "expected"), [
    # Reopened by the reviewer, nobody answered since — on anyone's thread.
    (_node("T", HUMAN, resolved=False, replies=(_reply("fixed in abc1234"), PERSIST_REPLY)), True),
    (_node("T", _X, resolved=False, replies=(_reply("fixed"), PERSIST_REPLY)), True),
    (_node("T", HUMAN, resolved=False, replies=(_reply("looks fixed"), PERSIST_REPLY)), True),
    (_node("T", _X, resolved=False, author="github-actions",
           replies=(_reply("fixed"), PERSIST_REPLY)), True),
    # Being outdated makes no difference.
    (_node("T", HUMAN, resolved=False, outdated=True, replies=(PERSIST_REPLY,)), True),
    # Raised again on an outdated thread, then only commented on: a comment is
    # not an answer (0.3.0's stated answers; P1).
    (_node("T", HUMAN, resolved=False, outdated=True,
           replies=(PERSIST_REPLY, _reply("still not convinced"))), True),
    # The reviewer's own outdated thread with no reply needs an answer too:
    # outdated threads are never exempt (D1, P1).
    (_node("T", _X, resolved=False, outdated=True, author="github-actions"), True),
    # Someone answered, or only commented, after the reopen.
    (_node("T", HUMAN, resolved=False, replies=(PERSIST_REPLY, _reply("Fixed automatically"))), False),
    (_node("T", HUMAN, resolved=False, replies=(_reply("fixed"), PERSIST_REPLY, _reply("ok"))), True),
    # Re-resolved by someone who can answer.
    (_resolved_by_alice(_node("T", HUMAN, replies=(PERSIST_REPLY,))), False),
    # Ordinary human thread with a reply: not the reviewer's to audit.
    (_node("T", HUMAN, resolved=False, replies=(_reply("ok"),)), False),
    # The reply left as the root once someone deleted the thread's root:
    # it still needs an answer, outdated or not.
    (_node("T", PERSIST_REPLY, resolved=False, author="github-actions"), True),
    (_node("T", PERSIST_REPLY, resolved=False, outdated=True, author="github-actions"), True),
    (_node("T", PERSIST_REPLY, resolved=False, author="github-actions",
           replies=(_reply("Fixed in 1a2b3c4"),)), False),
    (_resolved_by_alice(_node("T", PERSIST_REPLY, author="github-actions")), False),
])
def test_gate_treats_reviewer_persists_reply_as_unanswered(
    node: dict[str, Any], expected: bool,
) -> None:
    reviewer = PRReviewer("owner/repo", code_host=_LiveHost([node]).mock)
    assert bool(reviewer.find_unreplied_comments(1).inline) is expected


# ------------------------------------------------------------------
# CLI
# ------------------------------------------------------------------


class _Result:
    def __init__(self, persisting: list[PersistingFinding]) -> None:
        self.summary = "s"
        self.findings: list[ReviewFinding] = []
        self.diff = "d"
        self.refuted: list[object] = []
        self.revised: list[object] = []
        self.duplicates: list[object] = []
        self.persisting = persisting
        self.fixed: list[object] = []
        self.rejected: list[object] = []
        self.unusable: list[str] = []
        self.unreviewed = Unreviewed()


ARGV = ["answerable", "--repo", "owner/repo", "--pr", "1"]


def test_cli_passes_persisting_to_post_review() -> None:
    pf = _persisting(_node("PRRT_h", HUMAN))
    with (
        patch.object(sys, "argv", ARGV),
        patch("answerable.cli.PRReviewer") as mock_cls,
        patch("answerable.cli.asyncio") as mock_asyncio,
    ):
        mock_asyncio.run.return_value = _Result([pf])
        mock_cls.return_value.post_review.return_value.posted = []
        mock_cls.return_value.post_review.return_value.reopened = [pf.finding]
        with pytest.raises(SystemExit) as exc:
            cli.main()

    assert exc.value.code == 1
    assert mock_cls.return_value.post_review.call_args.kwargs["persisting"] == [pf]


def _disputed_match() -> DuplicateFinding:
    (thread,) = PRReviewer._parse_review_threads([_disputed()])
    return DuplicateFinding(finding=_bug(), existing="T0 (review thread)", reason="same", thread=thread)


def test_cli_passes_disputed_matches_to_post_review() -> None:
    match = _disputed_match()
    result = _Result([])
    result.disputed_matches = [match]  # type: ignore[attr-defined]
    with (
        patch.object(sys, "argv", ARGV),
        patch("answerable.cli.PRReviewer") as mock_cls,
        patch("answerable.cli.asyncio") as mock_asyncio,
    ):
        mock_asyncio.run.return_value = result
        mock_cls.return_value.post_review.return_value = PostReviewResult(
            posted=[], reopened=[], filtered=[], skipped=[], disputed=[match.finding],
        )
        cli.main()

    assert mock_cls.return_value.post_review.call_args.kwargs["disputed_matches"] == [match]


def test_cli_dry_run_lists_disputed_matches(capsys: pytest.CaptureFixture[str]) -> None:
    match = _disputed_match()
    result = _Result([])
    result.disputed_matches = [match]  # type: ignore[attr-defined]
    with (
        patch.object(sys, "argv", [*ARGV, "--dry-run"]),
        patch("answerable.cli.PRReviewer") as mock_cls,
        patch("answerable.cli.asyncio") as mock_asyncio,
    ):
        mock_asyncio.run.return_value = result
        mock_cls.return_value._filter_tracked_findings.side_effect = lambda f, _pr=None: f
        with pytest.raises(SystemExit) as exc:
            cli.main()

    # Escalated, it would not block; a dry run escalates nothing.
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "Disputed on its thread (a real run escalates it to an issue): 1" in out
    assert "app/a.py:2 — Division by zero (disputed on T0 (review thread)): same" in out


@pytest.mark.parametrize(("tracked", "code"), [(False, 1), (True, 0)])
def test_cli_dry_run_counts_persisting(
    tracked: bool, code: int, capsys: pytest.CaptureFixture[str],
) -> None:
    pf = _persisting(_node("PRRT_h", HUMAN))

    def _filter(findings: list[ReviewFinding], _pr: int | None = None) -> list[ReviewFinding]:
        return [] if tracked else findings

    with (
        patch.object(sys, "argv", [*ARGV, "--dry-run"]),
        patch("answerable.cli.PRReviewer") as mock_cls,
        patch("answerable.cli.asyncio") as mock_asyncio,
    ):
        mock_asyncio.run.return_value = _Result([pf])
        mock_cls.return_value._filter_tracked_findings.side_effect = _filter
        with pytest.raises(SystemExit) as exc:
            cli.main()

    assert exc.value.code == code
    out = capsys.readouterr().out
    assert "Still broken on resolved threads (would reopen): 1" in out
    assert "app/a.py:2 — Division by zero (reopens T0 (review thread))" in out
