"""A dedupe match in another file is never reopened or escalated there."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from hosts import MAINTAINER, REVIEWER, comment_node, trusted

from answerable.identity import Actor
from answerable.markers import finding_marker
from answerable.review import (
    DuplicateFinding,
    PersistingFinding,
    PRReviewer,
    ReviewFinding,
    ReviewResult,
    ReviewThread,
)
from answerable.sdk import QueryResult, QueryUsage

TITLE = "Unchecked divide when computing y"
OWN = f"\U0001f41b **{TITLE}**\n\nx / 0 raises.\n\n{finding_marker('bug')}"


def _bug(title: str = TITLE, *, file: str = "app/a.py", line: int = 2) -> ReviewFinding:
    return ReviewFinding(
        file=file, line=line, severity="bug", title=title,
        description="y divides by zero", fix_plan="guard x",
    )


def _node(
    *, resolved: bool = False, replies: tuple[tuple[str, Actor], ...] = (),
) -> dict[str, Any]:
    root = comment_node(OWN, by=REVIEWER, databaseId=100, path="app/a.py", line=2)
    return {
        "id": "PRRT_0", "isResolved": resolved, "isOutdated": False,
        "comments": {"nodes": [root, *(comment_node(b, by=a) for b, a in replies)]},
    }


def _host(nodes: list[dict[str, Any]]) -> MagicMock:
    host = MagicMock()
    host.get_pr_review_threads.return_value = nodes
    host.list_issues.return_value = []
    host.get_pr_review_bodies.return_value = []
    host.get_pr_comment_bodies.return_value = []
    host.unresolve_review_thread.return_value = True
    host.create_issue.return_value = 99
    return trusted(host)


def _thread(node: dict[str, Any]) -> ReviewThread:
    (thread,) = PRReviewer._parse_review_threads([node])
    return thread


def _reviewer(host: MagicMock) -> PRReviewer:
    return PRReviewer("owner/repo", code_host=host, verify_findings=False)


class TestDedupeChoiceInAnotherFile:
    def test_a_disputed_match_in_another_file_is_not_escalated_there(self) -> None:
        # The dedupe session tied a bug in app/b.py to the reviewer's disputed
        # thread in app/a.py. Escalating would reply "Tracked in #99" on that
        # thread, which then counts as tracking a.py's own finding.
        node = _node(replies=(("Could not prove this defect: x is never 0.", MAINTAINER),))
        host = _host([node])
        bug = _bug("Leaked file handle", file="app/b.py", line=40)
        entry = DuplicateFinding(finding=bug, existing="T0", reason="same", thread=_thread(node))
        result = _reviewer(host).post_review(1, [], "S", diff=None, disputed_matches=[entry])
        host.create_issue.assert_not_called()
        host.reply_to_review_comment.assert_not_called()
        assert result.posted == [bug] and result.disputed == []

    def test_a_persisting_match_in_another_file_is_not_reopened_there(self) -> None:
        node = _node(resolved=True)
        host = _host([node])
        bug = _bug("Leaked file handle", file="app/b.py", line=40)
        persisting = PersistingFinding(finding=bug, thread=_thread(node), existing="T0", reason="same")
        result = _reviewer(host).post_review(1, [], "S", diff=None, persisting=[persisting])
        host.reply_to_review_comment.assert_not_called()
        host.unresolve_review_thread.assert_not_called()
        assert result.posted == [bug] and result.reopened == []

    @pytest.mark.asyncio
    async def test_the_dedupe_does_not_reopen_a_thread_in_another_file(self) -> None:
        node = _node(resolved=True)
        reviewer = _reviewer(_host([node]))
        bug = _bug("Leaked file handle", file="app/b.py", line=40)
        result = ReviewResult(findings=[bug])
        answer = {"duplicates": [{"id": 0, "existing": "T0", "reason": "same"}]}
        response = QueryResult(response=json.dumps(answer), usage=QueryUsage())
        with patch("answerable.review.query", new_callable=AsyncMock, return_value=response):
            await reviewer._dedupe(1, result)
        assert result.persisting == [] and result.disputed_matches == []
