"""Tests for the reviewer's disagreement → issue escalation flow."""

from __future__ import annotations

import json
import logging
from unittest.mock import MagicMock, patch

import pytest
from hosts import MAINTAINER, OUTSIDER, PR_AUTHOR, REVIEWER, issue_record, trusted, written

from answerable.github import GitHubClient, GitHubError
from answerable.identity import Actor, Authorship
from answerable.markers import _DEFECT_PERSISTS_MARKER
from answerable.review import PRReviewer, ReviewFinding, ReviewThread

# ------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------

LABELS = [{"name": "ai-review"}]
DEV = Actor("dev", False)  # a writer: the bridge reads push access by default

MULTI_FILE_DIFF = """\
diff --git a/a.py b/a.py
--- a/a.py
+++ b/a.py
@@ -1,3 +1,4 @@
 line1
+added
 line3
 line4
diff --git a/b.py b/b.py
--- a/b.py
+++ b/b.py
@@ -5,3 +5,4 @@
 existing
+new_line
 more
"""


def _make_finding(
    file: str = "app/review.py",
    title: str = "Unused import detected",
    severity: str = "suggestion",
) -> ReviewFinding:
    return ReviewFinding(
        file=file, line=10, severity=severity,
        title=title, description="desc", fix_plan="fix",
    )


def _graphql_thread_node(
    *,
    thread_id: str = "PRRT_1",
    is_resolved: bool = False,
    is_outdated: bool = False,
    comment_id: int = 100,
    path: str = "app/review.py",
    body: str = "\U0001f4a1 **Unused import detected**\n\nos is unused",
    reply_bodies: list[str] | None = None,
) -> dict[str, object]:
    comments: list[dict[str, object]] = [
        {"databaseId": comment_id, "path": path, "body": body, "author": {"login": "github-actions"}},
    ]
    for i, reply in enumerate(reply_bodies or []):
        comments.append({
            "databaseId": comment_id + 1 + i,
            "path": path,
            "body": reply,
        })
    return {
        "id": thread_id,
        "isResolved": is_resolved,
        "isOutdated": is_outdated,
        "comments": {"nodes": comments},
    }


def _reviewer(host: MagicMock | None = None) -> PRReviewer:
    if host is None:
        host = MagicMock()
        host.list_issues.return_value = []
        host.get_pr_review_threads.return_value = []
    return PRReviewer("owner/repo", code_host=trusted(host))


# ------------------------------------------------------------------
# _find_matching_issue
# ------------------------------------------------------------------


class TestFindMatchingIssue:
    def test_returns_matching_issue(self) -> None:
        finding = _make_finding()
        issues = [
            {"number": 42, "title": "Unused import", "body": "app/review.py", "labels": LABELS},
        ]
        result = PRReviewer._find_matching_issue(finding, issues)
        assert result is not None
        assert result["number"] == 42

    def test_returns_none_when_no_match(self) -> None:
        finding = _make_finding()
        issues = [
            {"number": 10, "title": "Unrelated issue", "body": "nothing"},
        ]
        assert PRReviewer._find_matching_issue(finding, issues) is None

    def test_returns_none_for_empty_issues(self) -> None:
        assert PRReviewer._find_matching_issue(_make_finding(), []) is None

    def test_returns_first_match(self) -> None:
        finding = _make_finding()
        issues = [
            {"number": 1, "title": "Unused import", "body": "app/review.py", "labels": LABELS},
            {"number": 2, "title": "Unused import found", "body": "app/review.py", "labels": LABELS},
        ]
        result = PRReviewer._find_matching_issue(finding, issues)
        assert result is not None
        assert result["number"] == 1


# ------------------------------------------------------------------
# _filter_tracked_findings — now applies to every severity
# ------------------------------------------------------------------


class TestFilterTrackedFindingsAllSeverities:
    """All severities are filtered when a matching open issue exists."""

    def test_filters_suggestion_tracked_by_issue(self) -> None:
        host = MagicMock()
        host.list_issues.return_value = [
            {"number": 42, "title": "Unused import", "body": "app/review.py", "labels": LABELS},
        ]
        reviewer = _reviewer(host)
        finding = _make_finding(severity="suggestion")

        result = reviewer._filter_tracked_findings([finding], 10)

        assert result == []

    def test_filters_nit_tracked_by_issue(self) -> None:
        host = MagicMock()
        host.list_issues.return_value = [
            {"number": 42, "title": "Unused import", "body": "app/review.py", "labels": LABELS},
        ]
        reviewer = _reviewer(host)
        finding = _make_finding(severity="nit")

        result = reviewer._filter_tracked_findings([finding], 10)

        assert result == []

    def test_passes_through_untracked_findings(self) -> None:
        host = MagicMock()
        host.list_issues.return_value = []
        reviewer = _reviewer(host)
        finding = _make_finding(severity="suggestion")

        result = reviewer._filter_tracked_findings([finding], 10)

        assert result == [finding]


# ------------------------------------------------------------------
# _thread_disputes_finding
# ------------------------------------------------------------------


class TestThreadDisputesFinding:
    def test_dispute_marker_on_last_reply(self) -> None:
        thread = ReviewThread(
            thread_id="T1", comment_id=1, path="f.py",
            body="bug",
            reply_bodies=["Could not prove this defect with a failing test."],
            reply_authors=["dev"], reply_by=[written(DEV)],
        )
        assert _reviewer()._thread_disputes_finding(thread) is True

    def test_legacy_bug_wording_still_recognized(self) -> None:
        thread = ReviewThread(
            thread_id="T1", comment_id=1, path="f.py",
            body="bug",
            reply_bodies=["Could not prove this bug with a failing test."],
            reply_authors=["dev"], reply_by=[written(DEV)],
        )
        assert _reviewer()._thread_disputes_finding(thread) is True

    def test_no_replies(self) -> None:
        thread = ReviewThread(
            thread_id="T1", comment_id=1, path="f.py",
            body="bug", reply_bodies=[],
        )
        assert _reviewer()._thread_disputes_finding(thread) is False

    def test_dispute_overridden_by_later_reply(self) -> None:
        """Only the last reply counts — a later reply (e.g. claim retry) cancels it."""
        thread = ReviewThread(
            thread_id="T1", comment_id=1, path="f.py",
            body="bug",
            reply_bodies=[
                "Could not prove this defect",
                "\u23f3 Working on a fix...",
            ],
            reply_authors=["dev", "dev"], reply_by=[written(DEV), written(DEV)],
        )
        assert _reviewer()._thread_disputes_finding(thread) is False


# ------------------------------------------------------------------
# _handle_disagreements — disagreement → issue flow
# ------------------------------------------------------------------


class TestHandleDisagreements:
    def test_escalates_disputed_finding_creates_issue(self) -> None:
        host = MagicMock()
        host.get_pr_review_threads.return_value = [
            _graphql_thread_node(
                reply_bodies=[
                    "Could not prove this defect with a failing test. "
                    "Leaving for human review.",
                ],
            ),
        ]
        host.list_issues.return_value = []
        host.create_issue.return_value = 99
        reviewer = _reviewer(host)
        finding = _make_finding(severity="suggestion")

        remaining, escalated = reviewer._handle_disagreements(10, [finding])

        assert remaining == []
        assert escalated == [finding]
        host.create_issue.assert_called_once()
        title, issue_body = host.create_issue.call_args[0]
        assert "Unused import" in title
        assert issue_body.endswith(
            "*Escalated by Answerable: a reply on the review thread "
            "disputed this finding, and a later review raised it again.*",
        )
        assert "suggestion" in host.create_issue.call_args[1]["labels"]
        host.reply_to_review_comment.assert_called_once()
        _pr, comment_id, body = host.reply_to_review_comment.call_args[0]
        assert comment_id == 100
        assert body == (
            "Tracked in #99 \u2014 this finding was disputed on the thread and "
            "raised again on a later review, so it is now tracked as an issue."
        )

    def test_similar_title_does_not_escalate(self) -> None:
        """A new bug that only shares words with a disputed one gets posted."""
        host = MagicMock()
        host.get_pr_review_threads.return_value = [
            _graphql_thread_node(reply_bodies=["Could not prove this defect."]),
        ]
        host.list_issues.return_value = []
        finding = _make_finding(title="Unused import in helper")

        assert _reviewer(host)._handle_disagreements(10, [finding]) == ([finding], [])
        host.create_issue.assert_not_called()

    def test_reply_failure_still_escalates_finding(self) -> None:
        """A transient reply failure after the issue is created must not
        propagate — the issue exists, so the finding is escalated (removed
        from the in-flight list), not left to be re-posted as a comment."""
        host = MagicMock()
        host.get_pr_review_threads.return_value = [
            _graphql_thread_node(
                reply_bodies=["Could not prove this defect."],
            ),
        ]
        host.list_issues.return_value = []
        host.create_issue.return_value = 99
        host.reply_to_review_comment.side_effect = GitHubError("network blip")
        reviewer = _reviewer(host)
        finding = _make_finding(severity="suggestion")

        remaining, escalated = reviewer._handle_disagreements(10, [finding])

        assert remaining == []
        assert escalated == [finding]
        host.create_issue.assert_called_once()
        host.reply_to_review_comment.assert_called_once()

    def test_reply_failure_logs_warning(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The orphaned-issue scenario logs a warning so the silent-orphan
        regression stays locked."""
        host = MagicMock()
        host.get_pr_review_threads.return_value = [
            _graphql_thread_node(
                reply_bodies=["Could not prove this defect."],
            ),
        ]
        host.list_issues.return_value = []
        host.create_issue.return_value = 99
        host.reply_to_review_comment.side_effect = GitHubError("network blip")
        reviewer = _reviewer(host)
        finding = _make_finding(severity="suggestion")

        with caplog.at_level(logging.WARNING, logger="answerable"):
            reviewer._handle_disagreements(10, [finding])

        assert "issue created but thread not linked" in caplog.text
        assert "Tracked in #99" in caplog.text

    def test_reply_failure_skips_in_memory_mirror(self) -> None:
        """On the failure path the thread state must NOT be annotated — the
        reply never landed on GitHub, so the mirror would falsely short-circuit
        a sibling finding away from re-tracking on a later run."""
        host = MagicMock()
        host.list_issues.return_value = []
        host.create_issue.return_value = 99
        host.reply_to_review_comment.side_effect = GitHubError("network blip")
        reviewer = _reviewer(host)
        thread = ReviewThread(
            thread_id="PRRT_1", comment_id=100, path="app/review.py",
            body="\U0001f4a1 **Unused import detected**\nos is unused",
            author="github-actions[bot]",
            reply_bodies=["Could not prove this defect."], reply_authors=["dev"], reply_by=[written(DEV)],
            is_resolved=False, is_outdated=False,
            root_by=written(REVIEWER),
        )
        finding = _make_finding(severity="suggestion")

        remaining, escalated = reviewer._handle_disagreements(
            10, [finding], threads=[thread],
        )

        assert escalated == [finding]
        assert remaining == []
        assert all("Tracked in #99" not in b for b in thread.reply_bodies)

    def test_escalates_disputed_finding_reuses_existing_issue(self) -> None:
        host = MagicMock()
        host.get_pr_review_threads.return_value = [
            _graphql_thread_node(
                reply_bodies=["Could not prove this defect."],
            ),
        ]
        host.list_issues.return_value = [
            {"number": 42, "title": "Unused import", "body": "app/review.py", "labels": LABELS},
        ]
        reviewer = _reviewer(host)
        finding = _make_finding(severity="suggestion")

        remaining, escalated = reviewer._handle_disagreements(10, [finding])

        assert remaining == []
        assert escalated == [finding]
        host.create_issue.assert_not_called()
        body = host.reply_to_review_comment.call_args[0][2]
        assert "Tracked in #42" in body

    def test_legacy_bug_wording_triggers_escalation(self) -> None:
        host = MagicMock()
        host.get_pr_review_threads.return_value = [
            _graphql_thread_node(
                reply_bodies=["Could not prove this bug with a failing test."],
            ),
        ]
        host.list_issues.return_value = []
        host.create_issue.return_value = 7
        reviewer = _reviewer(host)
        finding = _make_finding(severity="bug")

        remaining, escalated = reviewer._handle_disagreements(10, [finding])

        assert escalated == [finding]
        assert remaining == []
        host.create_issue.assert_called_once()

    def test_skips_thread_already_linked_to_issue(self) -> None:
        host = MagicMock()
        host.get_pr_review_threads.return_value = [
            _graphql_thread_node(
                reply_bodies=[
                    "Tracked in #42",
                    "Could not prove this defect.",
                ],
            ),
        ]
        host.list_issues.return_value = []
        reviewer = _reviewer(host)
        finding = _make_finding(severity="suggestion")

        remaining, escalated = reviewer._handle_disagreements(10, [finding])

        assert remaining == [finding]
        assert escalated == []
        host.create_issue.assert_not_called()
        host.reply_to_review_comment.assert_not_called()

    def test_escalates_disputed_thread_that_only_mentions_an_issue(self) -> None:
        host = MagicMock()
        host.get_pr_review_threads.return_value = [
            _graphql_thread_node(reply_bodies=["Same shape as #42.", "Could not prove this defect."]),
        ]
        host.list_issues.return_value = []
        host.create_issue.return_value = 99
        finding = _make_finding(severity="suggestion")

        remaining, escalated = _reviewer(host)._handle_disagreements(10, [finding])

        assert (remaining, escalated) == ([], [finding])

    def test_skips_resolved_disputed_thread(self) -> None:
        """Resolved threads must not be escalated even when they end with a
        ``Could not prove`` reply — the human resolution wins."""
        host = MagicMock()
        host.get_pr_review_threads.return_value = [
            _graphql_thread_node(
                is_resolved=True,
                reply_bodies=[
                    "Could not prove this defect with a failing test.",
                ],
            ),
        ]
        host.list_issues.return_value = []
        host.create_issue.return_value = 99
        reviewer = _reviewer(host)
        finding = _make_finding(severity="suggestion")

        remaining, escalated = reviewer._handle_disagreements(10, [finding])

        assert escalated == []
        assert remaining == [finding]
        host.create_issue.assert_not_called()
        host.reply_to_review_comment.assert_not_called()

    def test_skips_outdated_disputed_thread(self) -> None:
        """Outdated threads (commented code has changed) are not escalated:
        the code the dispute was about is gone."""
        host = MagicMock()
        host.get_pr_review_threads.return_value = [
            _graphql_thread_node(
                is_outdated=True,
                reply_bodies=[
                    "Could not prove this defect with a failing test.",
                ],
            ),
        ]
        host.list_issues.return_value = []
        host.create_issue.return_value = 99
        reviewer = _reviewer(host)
        finding = _make_finding(severity="suggestion")

        remaining, escalated = reviewer._handle_disagreements(10, [finding])

        assert escalated == []
        assert remaining == [finding]
        host.create_issue.assert_not_called()
        host.reply_to_review_comment.assert_not_called()

    def test_skips_thread_without_dispute_reply(self) -> None:
        host = MagicMock()
        host.get_pr_review_threads.return_value = [
            _graphql_thread_node(
                reply_bodies=["\u23f3 Working on a fix..."],
            ),
        ]
        host.list_issues.return_value = []
        reviewer = _reviewer(host)
        finding = _make_finding(severity="suggestion")

        remaining, escalated = reviewer._handle_disagreements(10, [finding])

        assert remaining == [finding]
        assert escalated == []
        host.create_issue.assert_not_called()

    def test_skips_finding_with_no_matching_thread(self) -> None:
        host = MagicMock()
        host.get_pr_review_threads.return_value = [
            _graphql_thread_node(path="other/file.py"),
        ]
        host.list_issues.return_value = []
        reviewer = _reviewer(host)
        finding = _make_finding(severity="suggestion")

        remaining, escalated = reviewer._handle_disagreements(10, [finding])

        assert remaining == [finding]
        assert escalated == []

    def test_no_threads_returns_findings_unchanged(self) -> None:
        host = MagicMock()
        host.get_pr_review_threads.return_value = []
        reviewer = _reviewer(host)
        finding = _make_finding(severity="suggestion")

        remaining, escalated = reviewer._handle_disagreements(10, [finding])

        assert remaining == [finding]
        assert escalated == []

    def test_empty_findings_short_circuits(self) -> None:
        host = MagicMock()
        reviewer = _reviewer(host)

        remaining, escalated = reviewer._handle_disagreements(10, [])

        assert remaining == []
        assert escalated == []
        host.get_pr_review_threads.assert_not_called()

    def test_disputed_finding_with_suggested_code(self) -> None:
        """Suggested-code findings embed the snippet in the escalated issue body."""
        host = MagicMock()
        host.get_pr_review_threads.return_value = [
            _graphql_thread_node(
                reply_bodies=["Could not prove this defect."],
            ),
        ]
        host.list_issues.return_value = []
        host.create_issue.return_value = 12
        reviewer = _reviewer(host)
        finding = ReviewFinding(
            file="app/review.py", line=10, severity="suggestion",
            title="Unused import detected",
            description="desc", fix_plan="",
            suggested_code="import sys",
        )

        remaining, escalated = reviewer._handle_disagreements(10, [finding])

        assert remaining == []
        assert escalated == [finding]
        _title, body = host.create_issue.call_args[0]
        assert "Suggested code" in body
        assert "import sys" in body

    def test_issue_creation_failure_leaves_finding_in_flight(self) -> None:
        host = MagicMock()
        host.get_pr_review_threads.return_value = [
            _graphql_thread_node(
                reply_bodies=["Could not prove this defect."],
            ),
        ]
        host.list_issues.return_value = []
        host.create_issue.return_value = None
        reviewer = _reviewer(host)
        finding = _make_finding(severity="suggestion")

        remaining, escalated = reviewer._handle_disagreements(10, [finding])

        assert remaining == [finding]
        assert escalated == []
        host.reply_to_review_comment.assert_not_called()

    def test_second_finding_matching_same_thread_does_not_create_duplicate(
        self,
    ) -> None:
        """A single thread containing two bold-titled blocks must not be
        escalated twice: a thread matches one finding at most."""
        root_body = (
            "\U0001f4a1 **Title A**\n\nDetails for A.\n\n"
            "\U0001f4a1 **Title B**\n\nDetails for B."
        )
        thread_node = {
            "id": "PRRT_1",
            "isResolved": False,
            "comments": {"nodes": [
                {"databaseId": 100, "path": "app/review.py",
                 "body": root_body, "author": {"login": "github-actions"}},
                {"databaseId": 101, "path": "app/review.py",
                      "body": "Could not prove this defect with a failing test."},
            ]},
        }
        host = MagicMock()
        host.get_pr_review_threads.return_value = [thread_node]
        host.list_issues.return_value = []
        host.create_issue.side_effect = [201, 202]
        reviewer = _reviewer(host)

        finding_a = _make_finding(title="Title A")
        finding_b = _make_finding(title="Title B")
        remaining, escalated = reviewer._handle_disagreements(
            10, [finding_a, finding_b],
        )

        assert host.create_issue.call_count == 1
        assert host.reply_to_review_comment.call_count == 1
        assert escalated == [finding_a]
        assert remaining == [finding_b]

    @pytest.mark.parametrize("by", [
        written(PR_AUTHOR),
        written(MAINTAINER, edited_by=PR_AUTHOR),
        written(REVIEWER),  # the reviewer's, but without the ai-review label
        written(OUTSIDER),  # no push access
    ])
    def test_issue_that_may_not_track_is_not_reused(self, by: Authorship) -> None:
        """An open issue that may not track a finding is never reused: a fresh
        one is filed (C1)."""
        host = MagicMock()
        host.get_pr_review_threads.return_value = [
            _graphql_thread_node(
                reply_bodies=["Could not prove this defect."],
            ),
        ]
        host.create_issue.return_value = 55
        reviewer = _reviewer(host)
        host.list_open_issues.side_effect = lambda **_: [issue_record(
            77, "review.py unused import detected", "app/review.py unused imports detected", by=by,
        )]
        host.get_push_permission.side_effect = lambda login: login == MAINTAINER.login
        finding = _make_finding(severity="suggestion")

        remaining, escalated = reviewer._handle_disagreements(10, [finding])

        assert remaining == []
        assert escalated == [finding]
        host.create_issue.assert_called_once()
        body = host.reply_to_review_comment.call_args[0][2]
        assert "Tracked in #55" in body
        assert "#77" not in body

    @pytest.mark.parametrize(("by", "reused"), [
        pytest.param(written(MAINTAINER), True, id="a-maintainers"),
        pytest.param(written(PR_AUTHOR), False, id="the-pr-authors-with-write-access"),
        pytest.param(written(OUTSIDER), False, id="an-outsiders"),
        pytest.param(written(MAINTAINER, edited_by=OUTSIDER), False, id="edited-by-an-outsider"),
        pytest.param(written(Actor("helper[bot]", True)), False, id="another-bots"),
    ])
    def test_a_look_alike_issue_is_reused_only_with_provenance(self, by: Authorship, reused: bool) -> None:
        """The one predicate decides reuse and holding (D5): a labelled
        issue with the finding's exact title and file is reused only when it
        may track the finding; otherwise a new issue is filed."""
        host = MagicMock()
        host.get_pr_review_threads.return_value = [
            _graphql_thread_node(reply_bodies=["Could not prove this defect."]),
        ]
        host.create_issue.return_value = 55
        reviewer = _reviewer(host)
        host.list_open_issues.side_effect = lambda **_: [issue_record(
            77, "AI Review: Unused import detected", "app/review.py has an unused import", by=by,
            labels=("ai-review",),
        )]
        host.get_push_permission.side_effect = lambda login: login in (MAINTAINER.login, PR_AUTHOR.login)
        finding = _make_finding(severity="suggestion")

        remaining, escalated = reviewer._handle_disagreements(10, [finding])

        assert (remaining, escalated) == ([], [finding])
        body = host.reply_to_review_comment.call_args[0][2]
        if reused:
            host.create_issue.assert_not_called()
            assert body.startswith("Tracked in #77 ")
        else:
            host.create_issue.assert_called_once()
            assert body.startswith("Tracked in #55 ") and "#77" not in body

    def test_matching_issue_without_number_falls_through_to_creation(self) -> None:
        """If `_find_matching_issue` returns a dict missing 'number', the handler
        falls through to creating a fresh issue rather than posting 'Tracked in #None'."""
        host = MagicMock()
        host.get_pr_review_threads.return_value = [
            _graphql_thread_node(
                reply_bodies=["Could not prove this defect."],
            ),
        ]
        # Matching issue present but the 'number' key is absent.  The merged
        # reviewer reads open issues through list_open_issues, so the node
        # goes through the client's own parser, as GitHub would send it.
        client = GitHubClient(repo="owner/repo")
        node = {
            "title": "Unused import", "body": "app/review.py", "lastEditedAt": None,
            "author": {"__typename": "User", "login": "dev"},
            "labels": {"nodes": [{"name": "ai-review"}]}, "timelineItems": {"nodes": []},
        }
        page = MagicMock(stdout=json.dumps({"data": {"repository": {"issues": {
            "nodes": [node], "pageInfo": {"hasNextPage": False, "endCursor": None},
        }}}}))
        host.create_issue.return_value = 55
        reviewer = _reviewer(host)
        host.list_open_issues.side_effect = lambda **kw: _listed(client, page, **kw)
        finding = _make_finding(severity="suggestion")

        remaining, escalated = reviewer._handle_disagreements(10, [finding])

        assert remaining == []
        assert escalated == [finding]
        host.create_issue.assert_called_once()
        body = host.reply_to_review_comment.call_args[0][2]
        assert "Tracked in #55" in body
        assert "#None" not in body


def _listed(client: GitHubClient, page: MagicMock, **kw: object) -> list[object]:
    with patch.object(client, "_run", return_value=page):
        return list(client.list_open_issues(**kw))


# ------------------------------------------------------------------
# post_review — escalation reply failure must not abort the pass
# ------------------------------------------------------------------


class TestPostReviewEscalationResilience:
    def test_reply_failure_does_not_abort_remaining_findings(self) -> None:
        """When a disputed finding's `Tracked in #N` reply raises, post_review
        must still post the other (non-disputed) findings — the reply failure
        cannot abort the issue-tracking filter, categorization, and posting
        stages that follow `_handle_disagreements`."""
        host = MagicMock()
        host.list_issues.return_value = []
        host.create_issue.return_value = 99
        host.reply_to_review_comment.side_effect = GitHubError("network blip")
        # One thread matching the disputed finding; the second finding has no
        # matching thread, so it must flow through to a new inline comment.
        host.get_pr_review_threads.return_value = [
            _graphql_thread_node(
                reply_bodies=["Could not prove this defect."],
            ),
        ]
        reviewer = _reviewer(host)
        disputed = _make_finding(title="Unused import detected")
        fresh = _make_finding(title="Dead code branch")

        result = reviewer.post_review(10, [disputed, fresh], "Summary")

        # The escalation reply was attempted once and failed — but post_review
        # returned normally and posted the surviving finding.
        host.reply_to_review_comment.assert_called_once()
        host.post_pr_review.assert_called_once()
        _pr, payload = host.post_pr_review.call_args[0]
        posted_bodies = " ".join(c["body"] for c in payload["comments"])
        assert "Dead code branch" in posted_bodies
        assert "Unused import detected" not in posted_bodies
        assert result.disputed == [disputed]
        assert result.posted == [fresh]


class TestPartlyPostedEscalations:
    """A post that fails after escalating still says what it escalated."""

    def _host(self, *nodes: dict[str, object]) -> MagicMock:
        host = MagicMock()
        host.list_issues.return_value = []
        host.create_issue.return_value = 99
        host.get_pr_review_threads.return_value = [
            _graphql_thread_node(reply_bodies=["Could not prove this defect."]), *nodes,
        ]
        return host

    def test_a_failed_review_records_the_escalated_finding(self) -> None:
        host = self._host()
        host.post_pr_review.side_effect = GitHubError("HTTP 502: bad gateway")
        reviewer = _reviewer(host)
        disputed = _make_finding(title="Unused import detected")
        fresh = _make_finding(title="Dead code branch")

        with pytest.raises(GitHubError):
            reviewer.post_review(10, [disputed, fresh], "Summary")

        host.create_issue.assert_called_once()
        partial = reviewer.partly_posted
        assert partial is not None
        assert (partial.posted, partial.reopened, partial.disputed) == ([], [], [disputed])

    def test_a_failed_reopen_records_the_escalated_finding(self) -> None:
        resolved = _graphql_thread_node(
            thread_id="PRRT_2", is_resolved=True, comment_id=200,
            body="\U0001f41b **Leak in close**\n\nthe file is never closed",
        )
        host = self._host(resolved)

        def reply(_pr: int, comment_id: int, _body: str) -> None:
            if comment_id == 200:
                raise GitHubError("HTTP 502: bad gateway")

        host.reply_to_review_comment.side_effect = reply
        reviewer = _reviewer(host)
        disputed = _make_finding(title="Unused import detected")
        leak = _make_finding(title="Leak in close", severity="bug")

        with pytest.raises(GitHubError):
            reviewer.post_review(10, [disputed, leak], "Summary")

        partial = reviewer.partly_posted
        assert partial is not None
        assert (partial.posted, partial.reopened, partial.disputed) == ([], [], [disputed])
        host.post_pr_review.assert_not_called()


# ------------------------------------------------------------------
# _categorize_by_thread_state — nit/suggestion not reopened
# ------------------------------------------------------------------


class TestCategorizeNitsNotReopened:
    def test_nit_in_resolved_thread_skipped_not_reopened(self) -> None:
        """Nits in resolved threads without issue links are skipped (not reopened)."""
        host = MagicMock()
        host.get_pr_review_threads.return_value = [
            _graphql_thread_node(is_resolved=True),
        ]
        reviewer = _reviewer(host)
        nit = _make_finding(severity="nit")

        new, skip, reopen = reviewer._categorize_by_thread_state(10, [nit])

        assert new == []
        assert len(skip) == 1
        assert reopen == []

    def test_suggestion_in_resolved_thread_skipped(self) -> None:
        host = MagicMock()
        host.get_pr_review_threads.return_value = [
            _graphql_thread_node(is_resolved=True),
        ]
        reviewer = _reviewer(host)
        suggestion = _make_finding(severity="suggestion")

        new, skip, reopen = reviewer._categorize_by_thread_state(10, [suggestion])

        assert new == []
        assert len(skip) == 1
        assert reopen == []

    def test_bug_in_resolved_thread_reopened(self) -> None:
        """Bugs in resolved threads without issue links get a 'defect persists' reply."""
        host = MagicMock()
        host.get_pr_review_threads.return_value = [{
            "id": "PRRT_1",
            "isResolved": True,
            "comments": {"nodes": [
                {"databaseId": 100, "path": "app/review.py",
                 "body": "\U0001f41b **Unused import detected**\n\nos is unused"},
            ]},
        }]
        reviewer = _reviewer(host)
        bug = ReviewFinding(
            file="app/review.py", line=10, severity="bug",
            title="Unused import detected", description="desc", fix_plan="fix",
        )

        new, skip, reopen = reviewer._categorize_by_thread_state(10, [bug])

        assert new == []
        assert skip == []
        assert len(reopen) == 1


# ------------------------------------------------------------------
# post_review — disagreement integration
# ------------------------------------------------------------------


class TestPostReviewDisputed:
    def test_disputed_finding_does_not_re_post(self) -> None:
        """When a thread disputes a finding, it is escalated to an issue and
        removed from the in-flight list — not re-posted as a new comment."""
        host = MagicMock()
        host.list_issues.return_value = []
        host.get_pr_review_threads.return_value = [
            _graphql_thread_node(
                reply_bodies=["Could not prove this defect."],
            ),
        ]
        host.create_issue.return_value = 77
        reviewer = _reviewer(host)

        findings = [_make_finding(severity="suggestion")]
        result = reviewer.post_review(10, findings, "Summary", diff=MULTI_FILE_DIFF)

        assert len(result.disputed) == 1
        assert result.posted == []
        host.create_issue.assert_called_once()
        # No new review payload should have been posted.
        host.post_pr_review.assert_not_called()

    def test_undisputed_finding_posts_normally(self) -> None:
        """A finding with no matching thread is posted as a new inline comment."""
        host = MagicMock()
        host.list_issues.return_value = []
        host.get_pr_review_threads.return_value = []
        reviewer = _reviewer(host)

        bug = ReviewFinding(
            file="a.py", line=2, severity="bug", title="Bug",
            description="Issue", fix_plan="Fix",
        )
        result = reviewer.post_review(10, [bug], "Summary", diff=MULTI_FILE_DIFF)

        assert result.disputed == []
        assert result.posted == [bug]
        host.create_issue.assert_not_called()


# ------------------------------------------------------------------
# A dispute on a thread that went outdated since
# ------------------------------------------------------------------


_BUG_ROOT = "\U0001f41b **Unused import detected**\n\nos is unused"
_DISPUTE = "Could not prove this defect: os is used by a plugin."
_PERSISTS = _DEFECT_PERSISTS_MARKER + " in the current PR:\n\n\U0001f41b **Unused import detected**"


class TestDisputedOutdatedThread:
    """A finding disputed on the reviewer's own thread, which then went outdated
    (the code under it changed), and found again by a later review."""

    def _host(self, *replies: str) -> MagicMock:
        host = MagicMock()
        host.list_issues.return_value = []
        host.create_issue.return_value = 99
        host.get_pr_review_threads.return_value = [
            _graphql_thread_node(is_outdated=True, body=_BUG_ROOT, reply_bodies=list(replies)),
        ]
        return host

    @pytest.mark.parametrize("replies", [
        pytest.param((_DISPUTE,), id="disputed"),
        pytest.param((_DISPUTE, _PERSISTS, _DISPUTE), id="disputed-again-after-defect-persists"),
    ])
    def test_a_bug_found_again_is_escalated_not_raised_again(self, replies: tuple[str, ...]) -> None:
        host = self._host(*replies)
        reviewer = _reviewer(host)
        bug = _make_finding(severity="bug")

        result = reviewer.post_review(10, [bug], "Summary", diff=None)

        assert result.disputed == [bug]
        assert (result.posted, result.reopened) == ([], [])
        host.create_issue.assert_called_once()
        host.reply_to_review_comment.assert_called_once()
        _pr, comment_id, body = host.reply_to_review_comment.call_args[0]
        assert comment_id == 100
        assert body.startswith("Tracked in #99 ")
        host.unresolve_review_thread.assert_not_called()
        host.post_pr_review.assert_not_called()

    def test_a_bug_whose_escalation_failed_is_raised_again(self) -> None:
        # No issue tracks the bug, and a dispute of the code as it was does
        # not answer it in the code as it is: the thread gets the "defect
        # persists" reply, as without the dispute, and the review fails.
        host = self._host(_DISPUTE)
        host.create_issue.return_value = None
        reviewer = _reviewer(host)
        bug = _make_finding(severity="bug")

        result = reviewer.post_review(10, [bug], "Summary", diff=None)

        host.create_issue.assert_called_once()
        assert result.reopened == [bug]
        assert (result.posted, result.skipped, result.disputed) == ([], [], [])
        _pr, comment_id, body = host.reply_to_review_comment.call_args[0]
        assert comment_id == 100
        assert body.startswith(_DEFECT_PERSISTS_MARKER)
        host.unresolve_review_thread.assert_not_called()

    def test_the_dry_run_leaves_it_to_its_thread(self) -> None:
        # A dry run escalates nothing.  A real run escalates the bug, which
        # then does not fail the review, so the dry run does not count it.
        host = self._host(_DISPUTE)
        bug = _make_finding(severity="bug")

        new, skip, reopen = _reviewer(host)._categorize_by_thread_state(10, [bug])

        assert (new, skip, reopen) == ([], [bug], [])

    def test_a_dispute_that_does_not_count_does_not_hold_the_bug_back(self) -> None:
        # A bot that is not in trusted-bots cannot answer, so its dispute is
        # nobody's answer: the thread still needs one, so the bug is raised
        # again there.
        host = self._host(_DISPUTE)
        host.get_pr_review_threads.return_value[0]["comments"]["nodes"][1]["author"] = {
            "__typename": "Bot", "login": "helper",
        }
        reviewer = PRReviewer("owner/repo", code_host=trusted(host))
        bug = _make_finding(severity="bug")

        result = reviewer.post_review(10, [bug], "Summary", diff=None)

        assert result.reopened == [bug]
        host.create_issue.assert_not_called()
        body = host.reply_to_review_comment.call_args[0][2]
        assert body.startswith(_DEFECT_PERSISTS_MARKER)

    def test_a_suggestion_found_again_is_skipped_as_before(self) -> None:
        # An outdated thread raises only a bug again; anything else found
        # there is skipped, with nothing to escalate.
        host = self._host(_DISPUTE)
        reviewer = _reviewer(host)
        suggestion = _make_finding(severity="suggestion")

        result = reviewer.post_review(10, [suggestion], "Summary", diff=None)

        assert result.skipped == [suggestion]
        assert result.disputed == []
        host.create_issue.assert_not_called()
        host.reply_to_review_comment.assert_not_called()

    def test_the_escalated_thread_is_answered_in_the_replies_check(self) -> None:
        host = self._host(_DISPUTE)
        reviewer = _reviewer(host)
        reviewer.post_review(10, [_make_finding(severity="bug")], "Summary", diff=None)
        tracked = host.reply_to_review_comment.call_args[0][2]

        audit_host = self._host(_DISPUTE, tracked)
        audit = _reviewer(audit_host).find_unreplied_comments(10)

        assert audit.inline == []
