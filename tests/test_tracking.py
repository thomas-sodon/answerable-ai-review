"""Which issues may track a finding, and which replies link a thread to one."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from hosts import MAINTAINER, OUTSIDER, PR_AUTHOR, REVIEWER, issue_record, written

from answerable.identity import Actor
from answerable.tracking import MAX_PERMISSION_LOOKUPS, IssueTracker, issue_records, links_issue
from answerable.trust import ESCALATION_LABEL, TrustContext

CTX = TrustContext(reviewer=REVIEWER, pr_author=PR_AUTHOR)


class TestLinksIssue:
    @pytest.mark.parametrize("text", [
        "Tracked in #12",
        "tracking #12",
        "Issue #12",
        "issue: #12",
        "see #12",
        "Fixed by #12",
        "fixed  by [#12](https://github.com/o/r/issues/12)",
        "Moved to https://github.com/o/r/issues/12",
        "Moved to https://GITHUB.com/O/R/issues/12",
    ])
    def test_explicit_references_link(self, text: str) -> None:
        assert links_issue(text, repo="o/r", host="github.com")

    @pytest.mark.parametrize("text", [
        "#12",
        "This was like #12 before",
        "needs work, cf #12",
        "issue12",
        "https://github.com/o/other/issues/12",
        "https://evil.example/o/r/issues/12",
        "https://github.com/o/r/pull/12",
        "",
    ])
    def test_loose_or_foreign_references_do_not(self, text: str) -> None:
        assert not links_issue(text, repo="o/r", host="github.com")

    def test_enterprise_host(self) -> None:
        url = "https://ghe.example.com/o/r/issues/3"
        assert links_issue(url, repo="o/r", host="ghe.example.com")
        assert not links_issue(url, repo="o/r", host="github.com")

    @pytest.mark.parametrize("value", [None, 12, ["see #1"]])
    def test_not_text_is_no_link(self, value: object) -> None:
        assert not links_issue(value, repo="o/r", host="github.com")

    def test_bad_repo_has_no_url_form(self) -> None:
        assert not links_issue("https://github.com/o/r/issues/1", repo="o", host="github.com")


def _tracker(*issues: object, push: bool | object = True, ctx: TrustContext = CTX) -> tuple[IssueTracker, MagicMock]:
    has_push = MagicMock(return_value=push)
    return IssueTracker(ctx, list(issues), has_push), has_push  # type: ignore[arg-type]


class TestIssueTracker:
    def test_a_maintainers_issue_tracks(self) -> None:
        tracker, has_push = _tracker(issue_record(1, "Bug"))
        assert tracker.may_track(tracker.issues[0])
        has_push.assert_called_once_with("maintainer")

    def test_a_reviewer_escalation_tracks(self) -> None:
        issue = issue_record(1, "Bug", by=written(REVIEWER), labels=(ESCALATION_LABEL, "bug"))
        tracker, has_push = _tracker(issue)
        assert tracker.may_track(issue)
        has_push.assert_not_called()

    @pytest.mark.parametrize("issue", [
        pytest.param(issue_record(1, "Bug", by=written(PR_AUTHOR)), id="by-pr-author"),
        pytest.param(issue_record(1, "Bug", by=written(MAINTAINER, edited_by=PR_AUTHOR)), id="edited-by-pr-author"),
        pytest.param(issue_record(1, "Bug", by=written(REVIEWER)), id="reviewer-without-label"),
        pytest.param(issue_record(1, "Bug", by=written(Actor("dependabot[bot]", True))), id="other-bot"),
        pytest.param(issue_record(1, "Bug", title_by=PR_AUTHOR), id="retitled-by-pr-author"),
        pytest.param(
            issue_record(1, "Bug", by=written(MAINTAINER), title_by=Actor("renovate[bot]", True)),
            id="retitled-by-a-bot",
        ),
        pytest.param(
            issue_record(1, "Bug", by=written(None)), id="unknown-author",
        ),
    ])
    def test_issues_that_may_not_track(self, issue: object) -> None:
        tracker, _ = _tracker(issue)
        assert not tracker.may_track(issue)  # type: ignore[arg-type]

    def test_unknown_title_setter_may_not_track(self) -> None:
        issue = issue_record(1, "Bug")
        issue = type(issue)(**{**issue.__dict__, "title_by": None})
        tracker, _ = _tracker(issue)
        assert not tracker.may_track(issue)

    @pytest.mark.parametrize("push", [False, None, "yes", MagicMock()])
    def test_an_author_without_push_access_may_not(self, push: object) -> None:
        issue = issue_record(1, "Bug", by=written(OUTSIDER))
        tracker, _ = _tracker(issue, push=push)
        assert not tracker.may_track(issue)

    def test_retitled_by_a_maintainer_still_tracks(self) -> None:
        issue = issue_record(1, "Bug", by=written(REVIEWER), labels=(ESCALATION_LABEL,), title_by=MAINTAINER)
        tracker, _ = _tracker(issue)
        assert tracker.may_track(issue)

    def test_nothing_tracks_when_the_pr_author_is_unknown(self) -> None:
        issue = issue_record(1, "Bug")
        tracker, _ = _tracker(issue, ctx=TrustContext(REVIEWER, None))
        assert not tracker.may_track(issue)

    def test_permission_lookups_are_cached_and_capped(self) -> None:
        issues = [
            issue_record(n, f"Bug {n}", by=written(Actor(f"user{n}", False)))
            for n in range(MAX_PERMISSION_LOOKUPS + 5)
        ]
        issues.append(issue_record(999, "Again", by=written(Actor("user0", False))))
        tracker, has_push = _tracker(*issues)
        verdicts = [tracker.may_track(i) for i in issues]
        assert has_push.call_count == MAX_PERMISSION_LOOKUPS
        assert verdicts[:MAX_PERMISSION_LOOKUPS] == [True] * MAX_PERMISSION_LOOKUPS
        assert verdicts[MAX_PERMISSION_LOOKUPS:-1] == [False] * 5
        assert verdicts[-1] is True  # user0 was asked about already

    def test_find_returns_the_first_matching_issue_that_may_track(self) -> None:
        bad = issue_record(1, "Null deref", by=written(PR_AUTHOR))
        good = issue_record(2, "Null deref")
        tracker, _ = _tracker(bad, good)
        assert tracker.find(lambda i: "Null" in i.title) is good
        assert tracker.find(lambda i: "other" in i.title) is None

    def test_issue_records_keeps_only_records(self) -> None:
        record = issue_record(1, "x")
        assert issue_records([record, {"number": 2}, None]) == [record]
        assert issue_records(None) == []
