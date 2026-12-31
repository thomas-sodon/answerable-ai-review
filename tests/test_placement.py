"""A finding on a line the diff doesn't show gets a thread on the nearest line that it does."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest
from hosts import MAINTAINER, OUTSIDER, PR_AUTHOR, REVIEWER, comment_node, trusted, written

from answerable.github import GitHubError
from answerable.markers import _DEFECT_PERSISTS_MARKER, FINDING_MARKER, finding_marker, parse_marker
from answerable.noise import NoisePolicy
from answerable.review import (
    DuplicateFinding,
    PRReviewer,
    ReviewFinding,
    ReviewThread,
    _parse_overflow_findings,
    _placed,
)

SHA = "e" * 40
DIFF = """\
diff --git a/a.py b/a.py
index 1111111..2222222 100644
--- a/a.py
+++ b/a.py
@@ -20,2 +20,3 @@
 one
+two
 three
"""
LINES = {"a.py": {20, 21, 22}}


def _finding(line: int = 60, **kw: Any) -> ReviewFinding:
    values: dict[str, Any] = {
        "file": "a.py", "line": line, "severity": "bug", "title": "Cache is never cleared",
        "description": "The cache keeps old rows.", "fix_plan": "Clear it.",
    }
    values.update(kw)
    return ReviewFinding(**values)


def _host(threads: list[dict[str, Any]] | None = None) -> MagicMock:
    host = trusted(MagicMock())
    host.get_pr_review_threads.return_value = threads or []
    host.get_pr_reviews.return_value = []
    host.list_issues.return_value = []
    return host


def _post(host: MagicMock, *findings: ReviewFinding, duplicates: list[DuplicateFinding] | None = None) -> Any:
    reviewer = PRReviewer("owner/repo", code_host=host, verify_findings=False)
    return reviewer.post_review(1, list(findings), "S", diff=DIFF, head_sha=SHA, duplicates=duplicates)


def _comment(finding: ReviewFinding) -> tuple[dict[str, Any], dict[str, Any]]:
    """The one comment *finding* is posted as, and the review's payload."""
    host = _host()
    assert _post(host, finding).posted == [finding], "the report names the finding's own line"
    (call,) = host.post_pr_review.call_args_list
    (comment,) = call.args[1]["comments"]
    return comment, call.args[1]


def _node(body: str, line: int, *, by: Any = REVIEWER) -> dict[str, Any]:
    return {
        "id": "T_1", "isResolved": False, "isOutdated": False, "resolvedBy": None,
        "comments": {"nodes": [comment_node(body, by=by, databaseId=100, path="a.py", line=line)]},
    }


def _threads(node: dict[str, Any]) -> list[ReviewThread]:
    """*node* as a run reads it."""
    reviewer = PRReviewer("owner/repo", code_host=_host([node]), verify_findings=False)
    return reviewer._parse_review_threads([node], reviewer._trust_context(1))


@pytest.mark.parametrize(("line", "placed", "away"), [(60, 22, 38), (3, 20, -17)])
def test_the_comment_is_on_the_nearest_line_and_names_the_findings_own(line: int, placed: int, away: int) -> None:
    comment, payload = _comment(_finding(line, suggested_code="cache.clear()"))
    assert (comment["path"], comment["line"]) == ("a.py", placed)
    lines = comment["body"].splitlines()
    assert lines[0].endswith("**Cache is never cleared**")
    assert lines[2] == f"*This is about line {line}, not the line this comment is on.*"
    assert "```suggestion" not in comment["body"], "it would replace the wrong line"
    assert "**Fix:** Clear it." in comment["body"]
    marker = parse_marker(comment["body"], FINDING_MARKER)
    assert marker is not None and marker.get("away") == str(away)
    assert _parse_overflow_findings(payload["body"]) == []


def test_a_finding_on_a_line_of_the_diff_is_posted_as_before() -> None:
    comment, _ = _comment(_finding(21, suggested_code="cache.clear()"))
    assert comment["line"] == 21
    assert "This is about line" not in comment["body"] and "away=" not in comment["body"]
    assert "```suggestion\ncache.clear()\n```" in comment["body"]


@pytest.mark.parametrize("finding", [_finding(0), _finding(60, file="b.py")])
def test_without_a_line_or_a_file_in_the_diff_it_stays_in_the_review_body(finding: ReviewFinding) -> None:
    assert _placed(finding, LINES) is finding
    host = _host()
    assert _post(host, finding).posted == [finding]
    (call,) = host.post_pr_review.call_args_list
    assert call.args[1]["comments"] == []
    assert [f.file for f in _parse_overflow_findings(call.args[1]["body"])] == [finding.file]


def test_between_two_lines_as_near_the_upper_one_is_taken() -> None:
    assert _placed(_finding(30), {"a.py": {20, 40}}).line == 20


@pytest.mark.parametrize("moved", [0, 7])
def test_a_later_run_knows_the_finding_by_its_own_line(moved: int) -> None:
    """*moved*: code above the thread grew, and GitHub moved the thread with it."""
    comment, _ = _comment(_finding())
    node = _node(comment["body"], comment["line"] + moved)
    again = _finding(60 + moved)
    host = _host([node])
    assert (_post(host, again).posted, _post(host, again).skipped) == ([], [again])
    host.post_pr_review.assert_not_called()


def test_a_reworded_finding_is_held_at_its_own_line_and_not_at_the_threads() -> None:
    comment, _ = _comment(_finding())
    node = _node(comment["body"], comment["line"])
    (thread,) = _threads(node)
    assert (thread.line, thread.place_line) == (22, 60)
    there, elsewhere = _finding(58, title="Old rows stay"), _finding(22, title="Old rows stay")
    assert _post(_host([node]), duplicates=[_dup(there, node)]).posted == []
    assert _post(_host([node]), duplicates=[_dup(elsewhere, node)]).posted == [elsewhere]


def _dup(finding: ReviewFinding, node: dict[str, Any], *, by: Any = REVIEWER, item: str = "T0") -> DuplicateFinding:
    (thread,) = _threads(node)
    return DuplicateFinding(
        finding=finding, existing=f"{item} (item)", reason="same", thread=thread, item=item, by=written(by),
    )


def test_a_marker_someone_else_wrote_moves_no_finding_out_of_sight() -> None:
    body = "🐛 **Cache is never cleared**\n" + finding_marker("bug", away=38)
    bug = _finding()
    assert _post(_host([_node(body, 22, by=OUTSIDER)]), bug).posted == [bug]


@pytest.mark.parametrize("by", [OUTSIDER, PR_AUTHOR, MAINTAINER])
def test_the_distance_is_read_from_the_reviewers_own_findings_alone(by: Any) -> None:
    """Else its author could tell the sessions a made-up line, or pair the thread with any finding."""
    body = "🐛 **Cache is never cleared**\n" + finding_marker("bug", away=38)
    (thread,) = _threads(_node(body, 22, by=by))
    assert (thread.away, thread.place) == (0, "a.py:22")
    assert PRReviewer._match_rank(_finding(), thread) is None
    (own,) = _threads(_node(body, 22))
    assert (own.away, own.place_line) == (38, 60)
    edited = _node(body, 22)
    edited["comments"]["nodes"][0] = comment_node(body, by=REVIEWER, edited_by=by, databaseId=100, path="a.py", line=22)
    assert _threads(edited)[0].away == 0
    assert PRReviewer._parse_review_threads([_node(body, 22)])[0].away == 0, "without a trust context"


@pytest.mark.parametrize("marker", ["", "\n" + finding_marker("bug", away=38)])
def test_a_maintainers_reply_on_a_forged_thread_holds_nothing_elsewhere(marker: str) -> None:
    """The pull request's author can put any marker into a comment of their own."""
    node = _node("Fine as it is." + marker, 22, by=PR_AUTHOR)
    node["comments"]["nodes"].append(comment_node("Tracked in #12", by=MAINTAINER, databaseId=101, path="a.py", line=22))
    suggestion = _finding(severity="suggestion")
    result = _post(_host([node]), duplicates=[_dup(suggestion, node, by=MAINTAINER, item="T0.1")])
    assert result.posted == [suggestion]


@pytest.mark.parametrize(("title", "posted"), [("Cache is never cleared", False), ("Rows leak", True)])
def test_a_resolved_thread_holds_only_its_own_title(title: str, posted: bool) -> None:
    """The distance may be out of date by then, and nobody looks at the thread any more."""
    comment, _ = _comment(_finding(severity="suggestion"))
    node = {**_node(comment["body"], comment["line"]), "isResolved": True, "resolvedBy": {"login": "maintainer"}}
    (thread,) = _threads(node)
    reviewer = PRReviewer("owner/repo", code_host=_host([node]), verify_findings=False)
    at_place = reviewer._at_place(_finding(61, title=title), thread, reviewer._trust_context(1))
    assert at_place is not posted


def test_a_defect_persists_reply_gives_a_resolved_thread_its_title_too() -> None:
    comment, _ = _comment(_finding())
    node = {**_node(comment["body"], comment["line"]), "isResolved": True, "resolvedBy": {"login": "maintainer"}}
    reply = f"{_DEFECT_PERSISTS_MARKER} in the current PR:\n\n🐛 **Rows leak**"
    node["comments"]["nodes"].append(comment_node(reply, by=REVIEWER, databaseId=101, path="a.py", line=22))
    (thread,) = _threads(node)
    reviewer = PRReviewer("owner/repo", code_host=_host([node]), verify_findings=False)
    ctx = reviewer._trust_context(1)
    assert reviewer._at_place(_finding(61, title="Rows leak"), thread, ctx)
    assert not reviewer._at_place(_finding(61, title="Something else"), thread, ctx)
    assert not reviewer._at_place(_finding(90, title="Rows leak"), thread, ctx)


@pytest.mark.parametrize(("body", "line", "note"), [("moved", 22, True), ("own", 55, False), ("own", 60, False)])
def test_a_defect_persists_reply_suggests_nothing_for_another_line(body: str, line: int, note: bool) -> None:
    """GitHub applies a suggestion to the line of the thread, whatever the reply says."""
    text = {
        "moved": _comment(_finding())[0]["body"],
        "own": PRReviewer._format_finding_body(_finding()),
    }[body]
    node = {**_node(text, line), "isResolved": True, "resolvedBy": {"login": "maintainer", "__typename": "User"}}
    host = _host([node])
    host.unresolve_review_thread.return_value = True
    bug = _finding(suggested_code="cache.clear()")
    assert _post(host, bug).reopened == [bug]
    (call,) = host.reply_to_review_comment.call_args_list
    reply = call.args[2]
    assert ("*This is about line 60, not the line this comment is on.*" in reply) is note
    assert ("```suggestion" in reply) is (line == 60)


def test_when_the_code_between_grew_the_finding_is_posted_again_and_not_lost() -> None:
    comment, _ = _comment(_finding())
    moved = _finding(90)
    assert _post(_host([_node(comment["body"], comment["line"])]), moved).posted == [moved]


def test_the_sessions_and_the_agent_prompt_get_the_findings_own_line() -> None:
    comment, _ = _comment(_finding())
    node = _node(comment["body"], 29)
    (thread,) = _threads(node)
    assert thread.place == "a.py:67 (its comment is on line 29)"
    assert PRReviewer._thread_place(thread)[0] == thread.place
    body = PRReviewer._format_finding_body(_placed(_finding(), LINES), noise=NoisePolicy(agent_prompt=True))
    assert "a.py:60: Cache is never cleared" in body and "a.py:22" not in body


def test_without_a_diff_every_finding_keeps_its_line() -> None:
    host = _host()
    reviewer = PRReviewer("owner/repo", code_host=host, verify_findings=False)
    held = _finding(60, title="Rows leak")
    node = _node("🐛 **Else**", 5, by=OUTSIDER)
    result = reviewer.post_review(1, [_finding(10)], "S", diff=None, duplicates=[_dup(held, node, by=OUTSIDER)])
    assert result.posted == [_finding(10), held]
    (call,) = host.post_pr_review.call_args_list
    assert "This is about line" not in str(call.args[1])


def test_a_review_that_stops_part_way_names_the_findings_own_line() -> None:
    host = _host()
    host.post_pr_review.side_effect = [None, GitHubError("no more")]
    far = [_finding(n + 1, file="b.py", title=f"Finding {n} " + "t" * 60) for n in range(1200)]
    reviewer = PRReviewer("owner/repo", code_host=host, verify_findings=False)
    own = _finding()
    with pytest.raises(GitHubError):
        reviewer.post_review(1, [own, *far], "S", diff=DIFF, head_sha=SHA)
    assert reviewer.partly_posted is not None
    assert reviewer.partly_posted.posted[0] is own


@pytest.mark.parametrize(("line", "away", "place"), [(None, 5, None), (0, 5, 0), (3, -9, 1), (3, 0, 3)])
def test_the_place_of_a_thread(line: int | None, away: int, place: int | None) -> None:
    thread = ReviewThread(thread_id="T", comment_id=1, path="a.py", body="", line=line, away=away)
    assert thread.place_line == place
