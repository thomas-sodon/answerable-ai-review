"""Resolved threads whose defect persists get a reply and are unresolved."""

from __future__ import annotations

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
    PersistingFinding,
    PRReviewer,
    ReviewFinding,
    ReviewResult,
    _overflow_fingerprint,
)
from answerable.sdk import QueryResult, QueryUsage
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
async def test_non_bug_repeating_resolved_thread_is_a_duplicate() -> None:
    result = await _dedupe(
        [_node("PRRT_h", HUMAN)], [_bug(severity="suggestion")],
        [{"id": 0, "existing": "T0", "reason": "r"}],
    )
    assert result.persisting == []
    assert len(result.duplicates) == 1


@pytest.mark.asyncio
async def test_one_persisting_finding_per_thread() -> None:
    result = await _dedupe(
        [_node("PRRT_own", OWN, author="github-actions")], [_bug("Zero division"), _bug("Divides by zero")],
        [{"id": 0, "existing": "T0"}, {"id": 1, "existing": "T0"}],
    )
    assert [p.finding.title for p in result.persisting] == ["Zero division"]
    assert [d.finding.title for d in result.duplicates] == ["Divides by zero"]


# ------------------------------------------------------------------
# Dedupe matches on a disputed thread
# ------------------------------------------------------------------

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


@pytest.mark.asyncio
async def test_dedupe_reopens_a_resolved_outdated_thread_for_a_bug() -> None:
    node = _node("PRRT_own", OWN, outdated=True, author="github-actions")
    cited = [{"id": 0, "existing": "T0", "reason": "r"}]
    result = await _dedupe([node], [_bug()], cited)
    assert (result.findings, len(result.persisting), result.duplicates) == ([], 1, [])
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


# ------------------------------------------------------------------
# A bug the verifier revised down
# ------------------------------------------------------------------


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
