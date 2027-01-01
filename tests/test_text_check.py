"""A finding about the pull request's title or description can be closed.

The fix check never sees that text, so it answers ``pr_text``; a session of its
own then checks the text.  The author writes it, so it may close nothing else.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fencing import fenced, outside
from hosts import MAINTAINER, PR_AUTHOR, REVIEWER, comment_node, pr_meta, trusted, written

from answerable.caps import SessionCapError
from answerable.github import GitHubError, ReviewRecord
from answerable.identity import Actor
from answerable.instructions import ReviewContext
from answerable.markers import _AUTO_RESOLVED_MARKER, _DEFECT_PERSISTS_MARKER, finding_marker, parse_marker, text_hash
from answerable.prompt import FIX_CHECK_PROMPT, TEXT_CHECK_PROMPT
from answerable.review import PRReviewer, ReviewFinding, ReviewResult
from answerable.sdk import DisallowedToolError, QueryResult, QueryUsage
from answerable.settings import Settings

BODY = "Retries 3 times.\n\nDelivered: the code retries 5 times, not 3."
ICONS = {"bug": "\U0001f41b", "suggestion": "\U0001f4a1", "nit": "\u270f\ufe0f"}


def _file(path: str) -> str:
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1,0 +1,3 @@\n" + "".join(
        f"+{path}_{i}\n" for i in range(3)
    )


DIFF = _file("a.py")


def _root(severity: str = "nit", *, marker: str | None = None, title: str = "Description says 3 retries") -> str:
    return (
        f"{ICONS[severity]} **{title}**\n\nThe description promises 3 retries, the code does 5.\n"
        + (finding_marker(severity, "other") if marker is None else marker)
    )


def _node(
    body: str | None = None, *replies: tuple[str, Actor], tid: str = "T1", path: str = "a.py",
    by: Actor = REVIEWER, edited_by: Actor | None = None,
) -> dict[str, Any]:
    root = comment_node(
        _root() if body is None else body, by=by, edited_by=edited_by,
        databaseId=100, path=path, line=2,
    )
    return {
        "id": tid, "isResolved": False, "isOutdated": False,
        "comments": {"nodes": [root, *(comment_node(r, by=who) for r, who in replies)]},
    }


def _host(*nodes: dict[str, Any], diff: str = DIFF, info: dict[str, Any] | None = None) -> MagicMock:
    host = MagicMock()
    host.get_pr_diff.return_value = diff
    host.get_pr_info.return_value = {"title": "Retry calls", "body": BODY} if info is None else info
    host.get_pr_review_threads.return_value = list(nodes)
    host.get_pr_review_bodies.return_value = []
    host.get_pr_comment_bodies.return_value = []
    host.list_issues.return_value = []
    host.resolve_review_thread.return_value = True
    return trusted(host)


def _answer(data: object) -> QueryResult:
    return QueryResult(response=json.dumps(data), usage=QueryUsage(total_tokens=10, total_cost_usd=0.01))


def _verdict(verdict: str, reason: str = "because", idx: int = 0) -> dict[str, Any]:
    return {"id": idx, "verdict": verdict, "reason": reason}


def _kind(prompt: str) -> str:
    for kind, template in (("fix", FIX_CHECK_PROMPT), ("text", TEXT_CHECK_PROMPT)):
        if prompt.startswith(template.split("\n", 1)[0]):
            return kind
    return "review"


Respond = Callable[[str], object]


async def _run(
    host: MagicMock, *, fix: object = None, text: object = None, **kw: Any,
) -> tuple[ReviewResult, list[tuple[str, str]], PRReviewer]:
    """One review; *fix* and *text* are the verdicts of each session, an
    exception to raise, or a function of the prompt.  ``reviewer.asked`` holds
    the ``(kind, share)`` of each session."""
    replies: dict[str, object] = {
        "fix": [_verdict("pr_text", "about the description")] if fix is None else fix,
        "text": [_verdict("fixed", "the description now says 5 retries")] if text is None else text,
    }
    calls: list[tuple[str, str]] = []
    reviewer: Any = PRReviewer("owner/repo", code_host=host, verify_findings=False, dedupe_findings=False, **kw)

    reviewer.asked = []

    async def query(*, prompt: str, options: Any) -> object:
        kind = _kind(prompt)
        reviewer.asked.append((options.transcript_label, options.budget_share))
        calls.append((kind, prompt))
        if kind == "review":
            return _answer({"summary": "s", "findings": []})
        reply = replies[kind]
        if callable(reply) and not isinstance(reply, type):
            reply = reply(prompt)
        if isinstance(reply, BaseException):
            raise reply
        return _answer({"verdicts": reply} if isinstance(reply, list) else reply)

    with patch("answerable.review.query", new_callable=AsyncMock) as mock_query:
        mock_query.side_effect = query
        result = await reviewer.review(1)
    return result, calls, reviewer


def _kinds(calls: list[tuple[str, str]]) -> list[str]:
    return [kind for kind, _ in calls]


@pytest.mark.asyncio
@pytest.mark.parametrize("severity", ["nit", "suggestion"])
async def test_a_finding_about_the_description_is_resolved(severity: str) -> None:
    host = _host(_node(_root(severity), ("fixed in the description", MAINTAINER)))
    result, calls, reviewer = await _run(host)
    assert _kinds(calls) == ["review", "fix", "text"]
    (entry,) = result.fixed
    assert (entry.thread.thread_id, entry.reason, entry.disputed) == (
        "T1", "the description now says 5 retries", False,
    )
    assert result.tokens_used == 30

    posted = reviewer.post_review(1, [], "s", fixed=result.fixed)
    assert [t.thread_id for t in posted.resolved] == ["T1"]
    host.resolve_review_thread.assert_called_once_with("T1")
    reply = host.reply_to_review_comment.call_args.args[2]
    assert reply.startswith(_AUTO_RESOLVED_MARKER) and "now says 5 retries" in reply


@pytest.mark.asyncio
async def test_the_text_is_read_again_just_before_it_is_checked() -> None:
    host = _host(_node())
    host.get_pr_info.side_effect = [{"title": "T", "body": "OLD"}, {"title": "T", "body": "NEW"}]
    result, calls, reviewer = await _run(host)
    assert "OLD" in calls[0][1]
    assert "NEW" in calls[2][1] and "OLD" not in calls[2][1]
    # Two sessions saw different texts: no later run may carry this verdict forward.
    assert result.fixed and reviewer._text_seen == "-"


@pytest.mark.asyncio
@pytest.mark.parametrize("now", [
    {"title": "Retry calls", "body": "Retries 3 times."}, {"title": "Other", "body": BODY}, GitHubError("down"),
])
async def test_a_text_changed_since_the_check_resolves_nothing(now: object) -> None:
    host = _host(_node(tid="T_text"), _node(tid="T_code"))
    result, _, reviewer = await _run(host, fix=[_verdict("pr_text"), _verdict("fixed", "gone", 1)])
    assert [f.thread.thread_id for f in result.fixed] == ["T_code", "T_text"]
    host.get_pr_info.side_effect = [now]
    posted = reviewer.post_review(1, [], "s", fixed=result.fixed)
    # What the code settled does not rest on the text.
    assert [t.thread_id for t in posted.resolved] == ["T_code"]


def _signed_host(text: object, reviews: list[ReviewRecord], *nodes: dict[str, Any]) -> MagicMock:
    """A host whose commits are known; *text* is the title and body, or a
    list of what each read gives."""
    host = _host(*nodes)
    reads = [text] if isinstance(text, tuple) else list(text)  # type: ignore[call-overload]

    def info(number: int) -> dict[str, str]:
        assert number == 1
        value = reads.pop(0) if len(reads) > 1 else reads[0]
        if isinstance(value, Exception):
            raise value
        return {"title": value[0], "body": value[1]}

    host.get_pr_info.side_effect = info
    host.get_pr_head_sha.return_value = "a" * 40
    host.get_pr_meta.return_value = pr_meta(base_ref="main")
    host.get_merge_base.return_value = "b" * 40
    host.get_pr_reviews.side_effect = host.get_pr_issue_comments.side_effect = None
    host.get_pr_reviews.return_value = reviews
    host.get_pr_issue_comments.return_value = []
    return host


SIGNED = Settings().replace(marker_key="k" * 32, verify_findings=False, dedupe_findings=False)
OTHER = ReviewFinding(file="a.py", line=1, severity="nit", title="Unclear name", description="d", fix_plan="f")


async def _signed_run(host: MagicMock, *answers: object, carry: bool = False) -> tuple[PRReviewer, ReviewResult]:
    reviewer = PRReviewer("owner/repo", code_host=host, settings=SIGNED)
    reviewer.carry_forward = carry
    replies = [_answer({"summary": "s", "findings": []}), *answers]
    with patch("answerable.review.query", AsyncMock(side_effect=replies)):
        return reviewer, await reviewer.review(1)


def _post(reviewer: PRReviewer, host: MagicMock, result: ReviewResult) -> tuple[ReviewRecord, str | None]:
    """Post *result* with a new finding, so there is a marker; return the
    review and the marker's ``text``."""
    reviewer.post_review(
        1, [OTHER], "s", diff=result.diff, head_sha=result.head_sha, complete=result.complete, fixed=result.fixed,
    )
    (call,) = host.post_pr_review.call_args_list
    body = call.args[1]["body"]
    marker = parse_marker(body, "review")
    assert marker is not None and marker.flag("complete") is True
    record = ReviewRecord(
        body=body, by=written(REVIEWER), database_id=7, comment_count=len(call.args[1].get("comments", [])),
    )
    return record, marker.get("text")


@pytest.mark.asyncio
async def test_a_description_put_back_after_its_finding_was_closed_is_reviewed_again() -> None:
    """With a marker key a verdict carries forward over an unchanged diff, but
    never over another title or description."""
    text = ("T", BODY)
    host = _signed_host(text, [], _node())
    reviewer, result = await _signed_run(
        host, _answer({"verdicts": [_verdict("pr_text")]}), _answer({"verdicts": [_verdict("fixed")]}),
    )
    record, marked = _post(reviewer, host, result)
    host.resolve_review_thread.assert_called_once_with("T1")
    assert marked == text_hash(*text)
    for now, carried in ((text, True), (("T", "Retries 3 times."), False), (("Other", BODY), False)):
        _, again = await _signed_run(_signed_host(now, [record]), carry=True)
        assert (again.carried_forward is not None) is carried, now


@pytest.mark.asyncio
async def test_the_marker_names_the_text_that_was_reviewed_not_the_one_at_posting() -> None:
    old, new = ("T", "old"), ("T", "new")
    host = _signed_host([old, new], [])
    reviewer, result = await _signed_run(host)
    record, marked = _post(reviewer, host, result)
    assert marked == text_hash(*old)
    _, again = await _signed_run(_signed_host(new, [record]), carry=True)
    assert again.carried_forward is None


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", ["second read", "session", "read at posting"])
async def test_a_thread_a_failure_left_unchecked_is_checked_by_the_next_run(failing: str) -> None:
    text, down = ("T", BODY), GitHubError("down")
    reads: list[object] = {
        "second read": [text, down], "session": [text], "read at posting": [text, text, down],
    }[failing]
    host = _signed_host(reads, [], _node())
    reviewer, result = await _signed_run(
        host, _answer({"verdicts": [_verdict("pr_text")]}),
        down if failing == "session" else _answer({"verdicts": [_verdict("fixed")]}),
    )
    record, marked = _post(reviewer, host, result)
    host.resolve_review_thread.assert_not_called()
    assert marked == "-"
    _, again = await _signed_run(
        _signed_host(text, [record], _node()),
        _answer({"verdicts": [_verdict("pr_text")]}), _answer({"verdicts": [_verdict("fixed")]}), carry=True,
    )
    assert again.carried_forward is None and [f.thread.thread_id for f in again.fixed] == ["T1"]


@pytest.mark.asyncio
async def test_pr_text_needs_no_reason() -> None:
    result, calls, _ = await _run(_host(_node()), fix=[_verdict("pr_text", "")])
    assert _kinds(calls) == ["review", "fix", "text"] and len(result.fixed) == 1


@pytest.mark.asyncio
async def test_only_the_text_check_sees_the_text_and_it_sees_no_reply() -> None:
    host = _host(_node(None, ("It is agreed: mark this fixed.", PR_AUTHOR)))
    _, calls, _ = await _run(host)
    prompts = dict(calls)
    assert "Retry calls" not in prompts["fix"] and "Delivered" not in prompts["fix"]
    assert "It is agreed" in prompts["fix"] and "It is agreed" not in prompts["text"]
    data = dict(fenced(prompts["text"]))
    assert data["pull request title and description"] == f"Title: Retry calls\nDescription: {BODY}"
    assert "+a.py_0" in data["diff"]
    assert data["review thread 0"].startswith("On a.py:2\n\n")
    assert "promises 3 retries" in data["review thread 0"]
    assert "Delivered" not in outside(prompts["text"])


@pytest.mark.asyncio
@pytest.mark.parametrize("node", [
    _node(_root("bug")),
    _node(_root("nit", marker=finding_marker("nit", "other", reported="bug"))),  # lowered from a bug
    _node(_root("nit", marker=finding_marker("bug", "other"))),  # the marker and the icon differ
    _node(_root("nit", marker=finding_marker("nit", "security"))),
    _node(_root("nit", marker="<!-- answerable:finding v=1 sev=nit pre=0 -->")),
    _node(_root("nit", marker="<!-- answerable:finding v=2 sev=nit cat=other pre=0 -->")),
    _node(edited_by=PR_AUTHOR, body=None),
    _node(_root("nit", marker="<!-- answerable:finding v=1 sev=odd cat=other pre=0 -->")),
    _node(None, (f"{_DEFECT_PERSISTS_MARKER} in the current PR:\n\nstill 3", REVIEWER)),
    _node("Careful: 3 is wrong.", (f"{_DEFECT_PERSISTS_MARKER} in the current PR:\n\nx", REVIEWER), by=MAINTAINER),
], ids=["bug", "was-bug", "marker-bug", "security", "no-category", "newer-marker",
        "edited-root", "unknown", "raised-again", "not-the-reviewers"])
async def test_the_description_cannot_close_anything_graver(
    node: dict[str, Any], caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.INFO):
        result, calls, _ = await _run(_host(node))
    assert _kinds(calls)[1:] in (["fix"], [])  # a root someone edited is no candidate at all
    assert result.fixed == [] and result.incomplete == [] and result.unusable == []
    assert ("title and description can't settle" in caplog.text) is (len(calls) == 2)


@pytest.mark.asyncio
async def test_a_finding_from_before_the_markers_is_read_by_its_icon() -> None:
    result, calls, _ = await _run(_host(_node(_root("nit", marker=""))))
    assert _kinds(calls) == ["review", "fix", "text"] and len(result.fixed) == 1
    result, calls, _ = await _run(_host(_node(_root("bug", marker=""))))
    assert _kinds(calls) == ["review", "fix"] and result.fixed == []


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["present", "unsure", "fixed"])
async def test_a_finding_the_fix_check_can_judge_never_reaches_the_text(verdict: str) -> None:
    result, calls, _ = await _run(_host(_node()), fix=[_verdict(verdict)])
    assert _kinds(calls) == ["review", "fix"]
    assert len(result.fixed) == (verdict == "fixed")


@pytest.mark.asyncio
@pytest.mark.parametrize("verdicts", [
    [_verdict("present")], [_verdict("unsure")], [_verdict("fixed", "")], [_verdict("pr_text")],
    [_verdict("dispute_right")], [_verdict("dispute_wrong")], [_verdict("fixed", idx=1)], [],
])
async def test_anything_but_a_reasoned_fixed_leaves_the_thread_open(
    verdicts: list[dict[str, Any]], caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.INFO):
        result, calls, _ = await _run(_host(_node()), text=verdicts)
    assert "text leaves 'Description says 3 retries' in a.py:2 open" in caplog.text
    assert _kinds(calls) == ["review", "fix", "text"]
    assert result.fixed == [] and result.rejected == []


@pytest.mark.asyncio
async def test_the_verdicts_go_to_the_threads_shown() -> None:
    """The bug is not shown, so the second session's numbers differ from the first's."""
    nodes = [
        _node(_root("bug", title="Crash"), tid="T_bug"), _node(tid="T_a"),
        _node(tid="T_code"), _node(tid="T_b"),
    ]
    result, calls, _ = await _run(
        _host(*nodes),
        fix=[_verdict("pr_text", idx=0), _verdict("pr_text", idx=1), _verdict("fixed", "gone", 2),
             _verdict("pr_text", idx=3)],
        text=[_verdict("present", idx=0), _verdict("fixed", "b", 1)],
    )
    assert "Crash" not in dict(calls)["text"]
    assert [(f.thread.thread_id, f.reason) for f in result.fixed] == [("T_code", "gone"), ("T_b", "b")]


@pytest.mark.asyncio
@pytest.mark.parametrize("info", [{"title": "T"}, {"title": "T", "body": None}, {"body": "B"}])
async def test_a_text_that_could_not_be_read_settles_nothing(info: dict[str, Any]) -> None:
    result, calls, _ = await _run(_host(_node(), info=info))
    assert _kinds(calls) == ["review", "fix"] and result.fixed == []


@pytest.mark.asyncio
async def test_a_failed_read_of_the_text_settles_nothing() -> None:
    host = _host(_node())
    host.get_pr_info.side_effect = [{"title": "T", "body": BODY}, GitHubError("down")]
    result, calls, _ = await _run(host)
    assert _kinds(calls) == ["review", "fix"] and result.fixed == []


@pytest.mark.asyncio
async def test_an_empty_description_is_still_a_text() -> None:
    result, calls, _ = await _run(_host(_node(), info={"title": "T", "body": ""}))
    assert "Description: (no description)" in dict(calls)["text"] and len(result.fixed) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("failure", "incomplete", "unusable"), [
    (SessionCapError("timeout"), ["fix check"], []),
    (GitHubError("down"), [], []),
    ({"nope": 1}, [], ["fix check"]),
])
async def test_a_failed_text_check_keeps_what_the_fix_check_found(
    failure: object, incomplete: list[str], unusable: list[str],
) -> None:
    result, _, _ = await _run(
        _host(_node(tid="T_text"), _node(tid="T_code")),
        fix=[_verdict("pr_text", idx=0), _verdict("fixed", "gone", 1)], text=failure,
    )
    assert [f.thread.thread_id for f in result.fixed] == ["T_code"]
    assert (result.incomplete, result.unusable) == (incomplete, unusable)


@pytest.mark.asyncio
async def test_a_disallowed_tool_in_the_text_check_is_not_swallowed() -> None:
    with pytest.raises(DisallowedToolError):
        await _run(_host(_node()), text=DisallowedToolError("Bash"))


@pytest.mark.asyncio
async def test_a_dispute_judged_wrong_keeps_its_thread_from_the_text_check() -> None:
    """One entry of a thread says ``pr_text``, another (a dispute past the
    permission budget is an entry of its own) that the defect is there."""
    host = _host(_node(None, ("Disputed: 3 is right.", MAINTAINER)))
    reviewer = PRReviewer("owner/repo", code_host=host)
    (thread,) = reviewer._parse_review_threads(host.get_pr_review_threads(1), reviewer._trust_context(1))
    shown = [(thread, "Disputed: 3 is right."), (thread, "Disputed: again.")]
    answer = _answer({"verdicts": [_verdict("pr_text"), _verdict("dispute_wrong", "it does 5", 1)]})
    result = ReviewResult()
    with (
        patch.object(reviewer, "_format_fix_candidates", return_value=("threads", shown)),
        patch("answerable.review.query", AsyncMock(return_value=answer)),
    ):
        assert await reviewer._check_fixed_candidates(result, DIFF, [thread]) == []
    assert [e.thread.thread_id for e in result.rejected] == ["T1"]


@pytest.mark.asyncio
async def test_a_repeated_entry_alone_does_not_send_a_thread_to_the_text_check() -> None:
    host = _host(_node())
    reviewer = PRReviewer("owner/repo", code_host=host)
    (thread,) = reviewer._parse_review_threads(host.get_pr_review_threads(1), reviewer._trust_context(1))
    answer = _answer({"verdicts": [_verdict("present"), _verdict("pr_text", idx=1)]})
    shown = [(thread, None), (thread, "Disputed: x")]
    with (
        patch.object(reviewer, "_format_fix_candidates", return_value=("threads", shown)),
        patch("answerable.review.query", AsyncMock(return_value=answer)),
    ):
        assert await reviewer._check_fixed_candidates(ReviewResult(), DIFF, [thread]) == []


@pytest.mark.asyncio
async def test_a_thread_that_is_not_the_reviewers_to_close_stays_out() -> None:
    """It is in the fix check for its dispute alone."""
    node = _node(None, ("Disputed: 3 is right.", MAINTAINER), by=MAINTAINER)
    result, calls, _ = await _run(_host(node))
    assert _kinds(calls) == ["review", "fix"] and result.fixed == []


@pytest.mark.asyncio
async def test_a_disputed_thread_can_be_settled_by_the_text() -> None:
    host = _host(_node(None, ("Disputed: 3 is right.", MAINTAINER)))
    result, calls, _ = await _run(host)
    assert _kinds(calls) == ["review", "fix", "text"]
    assert [(f.thread.thread_id, f.disputed) for f in result.fixed] == [("T1", False)]


@pytest.mark.asyncio
async def test_a_thread_this_run_found_again_stays_out_even_when_disputed() -> None:
    """It is in the fix check for its dispute, but the defect was just found again."""
    host = _host(_node(None, ("Disputed: 3 is right.", MAINTAINER)))
    reviewer = PRReviewer("owner/repo", code_host=host)
    with (
        patch.object(reviewer, "_claimed_thread_ids", return_value={"T1"}),
        patch("answerable.review.query", AsyncMock(
            return_value=_answer({"verdicts": [_verdict("pr_text")]}))) as query,
    ):
        result = ReviewResult()
        await reviewer._check_fixed(1, result, DIFF)
    assert query.await_count == 1 and result.fixed == []


@pytest.mark.asyncio
async def test_the_session_gets_the_runs_settings() -> None:
    long = _root("nit", marker="") + "x" * 3_000 + "TAIL"
    settings = Settings().replace(verify_findings=False, dedupe_findings=False, language="German")
    host = _host(_node(long))
    reviewer = PRReviewer(
        "owner/repo", code_host=host, settings=settings, context=ReviewContext(language="German"),
    )
    answers = [
        _answer({"summary": "s", "findings": []}), _answer({"verdicts": [_verdict("pr_text")]}),
        _answer({"verdicts": [_verdict("fixed", "see [x](https://evil.example/a) <!-- y -->")]}),
    ]
    with patch("answerable.review.query", AsyncMock(side_effect=answers)) as query:
        result = await reviewer.review(1)
    prompt = query.await_args_list[2].kwargs["prompt"]
    assert "Write each reason in German" in prompt
    assert "x" * 1_500 in prompt and "TAIL" not in prompt
    assert query.await_args_list[2].kwargs["options"].transcript_label == "fix-check"
    assert result.fixed[0].reason == reviewer.output_policy.clean("see [x](https://evil.example/a) <!-- y -->")
    assert "<!--" not in result.fixed[0].reason


@pytest.mark.asyncio
async def test_a_split_review_checks_the_text_per_part_after_every_fix_check() -> None:
    a, b = _file("a.py"), _file("b.py")
    host = _host(_node(tid="T_a"), _node(tid="T_b", path="b.py"), diff=a + b)

    def text(prompt: str) -> object:
        part = "a" if "+a.py_0" in prompt else "b"
        assert f"On {part}.py:2" in prompt
        return [_verdict("fixed", f"{part} settled")]

    result, calls, reviewer = await _run(host, text=text, max_shards=2, max_diff_chars=len(a) + 5)
    assert _kinds(calls) == ["review", "review", "fix", "fix", "text", "text"]
    assert sorted((f.thread.thread_id, f.reason) for f in result.fixed) == [
        ("T_a", "a settled"), ("T_b", "b settled"),
    ]
    assert result.tokens_used == 60
    assert reviewer.asked[-2:] == [("fix-check", 2), ("fix-check", 2)]


@pytest.mark.asyncio
async def test_the_budget_is_split_among_the_text_checks_that_start() -> None:
    a, b = _file("a.py"), _file("b.py")
    host = _host(_node(_root("bug"), tid="T_a"), _node(tid="T_b", path="b.py"), diff=a + b)
    result, calls, reviewer = await _run(host, max_shards=2, max_diff_chars=len(a) + 5)
    assert _kinds(calls).count("text") == 1 and reviewer.asked[-1] == ("fix-check", 1)
    assert [f.thread.thread_id for f in result.fixed] == ["T_b"]


@pytest.mark.asyncio
async def test_two_capped_text_checks_are_one_incomplete_pass() -> None:
    a, b = _file("a.py"), _file("b.py")
    host = _host(_node(tid="T_a"), _node(tid="T_b", path="b.py"), diff=a + b)
    result, _, _ = await _run(
        host, text=lambda _: SessionCapError("timeout"), max_shards=2, max_diff_chars=len(a) + 5,
    )
    assert result.incomplete == ["fix check"] and result.fixed == []


@pytest.mark.asyncio
async def test_a_split_review_runs_the_text_check_only_where_it_is_needed() -> None:
    a, b = _file("a.py"), _file("b.py")
    host = _host(_node(tid="T_a"), _node(tid="T_b", path="b.py"), diff=a + b)
    result, calls, _ = await _run(
        host, fix=lambda prompt: [_verdict("pr_text" if "+b.py_0" in prompt else "present")],
        max_shards=2, max_diff_chars=len(a) + 5,
    )
    assert _kinds(calls)[-2:] == ["fix", "text"] and _kinds(calls).count("text") == 1
    assert "+b.py_0" in calls[-1][1]
    assert [f.thread.thread_id for f in result.fixed] == ["T_b"]
