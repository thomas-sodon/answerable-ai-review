"""Tests for the dedupe-against-existing-feedback session — SDK calls mocked."""

from __future__ import annotations

import json
import logging
import re
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fencing import nonce_of
from hosts import MAINTAINER, PR_AUTHOR, REVIEWER, trusted, written

from answerable.github import ReviewRecord
from answerable.identity import Actor
from answerable.review import (
    _DEDUPE_ITEM_CHARS,
    _OVERFLOW_SENTINEL_CLOSE,
    _OVERFLOW_SENTINEL_OPEN,
    DuplicateFinding,
    PRReviewer,
    ReviewFinding,
    ReviewThread,
    _overflow_fingerprint,
)
from answerable.sdk import DisallowedToolError, QueryResult, QueryUsage

DIFF = """\
diff --git a/app/a.py b/app/a.py
--- a/app/a.py
+++ b/app/a.py
@@ -1,2 +1,4 @@
 x = 1
+y = x / 0
+lock = None
 z = 2
"""

FINDINGS = [
    {"file": "app/a.py", "line": 2, "severity": "bug",
     "title": "Division by zero", "description": "y divides by zero",
     "fix_plan": "guard"},
    {"file": "app/a.py", "line": 3, "severity": "bug",
     "title": "Lock never acquired", "description": "lock is None",
     "fix_plan": "init lock"},
]


def _thread(
    body: str, *, path: str = "app/a.py", line: int | None = 2,
    author: str | None = "alice", resolved: bool = False,
    outdated: bool = False, replies: tuple[str, ...] = (),
) -> dict[str, Any]:
    root: dict[str, Any] = {"databaseId": 1, "path": path, "body": body, "line": line}
    if author is not None:
        # Without __typename, "github-actions" stands for the reviewer (hosts.with_authors).
        root["author"] = {"login": author}
    return {
        "id": "T", "isResolved": resolved, "isOutdated": outdated,
        "comments": {"nodes": [root, *({"body": r} for r in replies)]},
    }


# A review body that lists a finding outside the diff.
LISTING = f"s\n{_OVERFLOW_SENTINEL_OPEN}\n- a finding\n{_OVERFLOW_SENTINEL_CLOSE}"


def _make(*, path: str, resolved: bool = False, by: Actor = REVIEWER) -> ReviewThread:
    return ReviewThread(
        thread_id="T", comment_id=1, path=path, body="a finding", author=by.login,
        reply_bodies=[], reply_authors=[], is_resolved=resolved, root_by=written(by),
    )


def _host(
    threads: list[dict[str, Any]] | None = None,
    reviews: list[str] | None = None,
    comments: list[str] | None = None,
) -> MagicMock:
    host = MagicMock()
    host.get_pr_diff.return_value = DIFF
    host.get_pr_info.return_value = {"title": "Add y", "body": ""}
    host.get_pr_review_threads.return_value = threads or []
    host.get_pr_review_bodies.return_value = reviews or []
    host.get_pr_comment_bodies.return_value = comments or []
    # Everyone may write (0.3.0's get_permission "write"), through the bridge.
    return trusted(host)


def _result(data: object, tokens: int = 1000, cost: float | None = 0.05) -> QueryResult:
    return QueryResult(
        response=json.dumps(data),
        usage=QueryUsage(total_tokens=tokens, total_cost_usd=cost),
    )


def _review() -> QueryResult:
    return _result({"summary": "s", "findings": FINDINGS})


async def _run(
    host: MagicMock, *responses: object, dedupe: bool = True, verify: bool = False,
) -> tuple[Any, AsyncMock]:
    # The fix check is covered in test_resolve_fixed.py; keep it out of here.
    reviewer = PRReviewer(
        "owner/repo", code_host=host, verify_findings=verify, dedupe_findings=dedupe,
        resolve_fixed=False,
    )
    with patch("answerable.review.query", new_callable=AsyncMock) as mock_query:
        mock_query.side_effect = list(responses)
        result = await reviewer.review(1)
    return result, mock_query


HUMAN_THREAD = _thread("Careful: x / 0 will raise here.", author="alice")
# The login the host doubles read as the reviewer's (tests/hosts.py).
REVIEWER_LOGIN = "github-actions"


@pytest.mark.asyncio
async def test_duplicate_of_human_thread_is_dropped() -> None:
    suggestion = _result({"summary": "s", "findings": [
        {**FINDINGS[0], "severity": "suggestion"}, FINDINGS[1],
    ]})
    dedupe = _result({"duplicates": [
        {"id": 0, "existing": "T0", "reason": "alice already flagged the zero division"},
    ]})
    result, mock_query = await _run(_host(threads=[HUMAN_THREAD]), suggestion, dedupe)

    assert mock_query.await_count == 2
    assert [f.title for f in result.findings] == ["Lock never acquired"]
    assert len(result.duplicates) == 1
    dup = result.duplicates[0]
    assert isinstance(dup, DuplicateFinding)
    assert dup.finding.title == "Division by zero"
    assert dup.existing == "T0 (review thread on app/a.py:2 by @alice (open))"
    assert dup.reason == "alice already flagged the zero division"


@pytest.mark.asyncio
async def test_a_bug_repeating_a_human_thread_is_posted_anyway() -> None:
    """A person's open thread does not gate the merge, so a verified bug that
    repeats it is posted rather than dropped."""
    dedupe = _result({"duplicates": [
        {"id": 0, "existing": "T0", "reason": "alice already flagged the zero division"},
    ]})
    result, _ = await _run(_host(threads=[HUMAN_THREAD]), _review(), dedupe)

    assert [f.title for f in result.findings] == ["Division by zero", "Lock never acquired"]
    assert result.duplicates == []
    (reposted,) = result.reposted
    assert reposted.finding.title == "Division by zero"
    assert reposted.existing == "T0 (review thread on app/a.py:2 by @alice (open))"
    assert reposted.reason == "alice already flagged the zero division"


@pytest.mark.asyncio
async def test_dedupe_is_a_separate_session_seeing_all_feedback_kinds() -> None:
    host = _host(
        threads=[
            HUMAN_THREAD,
            _thread("old note", author=None, line=None, resolved=True, outdated=True,
                    replies=("fixed in abc123", "")),
        ],
        reviews=["", "Other-bot summary: the lock is never initialised."],
        comments=["LGTM once the lock is fixed"],
    )
    _, mock_query = await _run(host, _review(), _result({"duplicates": []}))

    review_call, dedupe_call = mock_query.await_args_list
    prompt = dedupe_call.kwargs["prompt"]
    assert prompt != review_call.kwargs["prompt"]
    assert "deduplicating an automated pull-request review" in prompt
    # Both candidate findings, as claims.
    assert "### Finding 0" in prompt and "### Finding 1" in prompt
    assert "Lock never acquired" in prompt
    # Every kind of existing feedback, with ids and state in Answerable's
    # heading, and the place and author, which are the PR's, in the fence.
    fence = f"<untrusted-{nonce_of(prompt)} source="
    assert "### T0 — review thread (open)\n" + fence + '"existing item t0">\nOn app/a.py:2 by @alice\n' in prompt
    # The host double reads a root without an author as the reviewer's.
    assert "### T1 — review thread (resolved, outdated)\n" in prompt
    assert "On app/a.py by @answerable-reviewer[bot]\n" in prompt
    # Someone else's reply on a thread is an item of its own (the host double
    # reads a reply without an author as a maintainer's).
    assert (
        "### P1.0 — reply on review thread T1\n" + fence
        + '"existing item p1.0">\nOn app/a.py by @maintainer\n\nfixed in abc123' in prompt
    )
    assert "Reply: fixed in abc123" not in prompt
    assert "### R1 — review summary\n" + fence + '"existing item r1">\nOther-bot summary' in prompt
    assert "### R0" not in prompt  # empty review body skipped
    assert "### C0 — conversation comment\n" + fence + '"existing item c0">\nLGTM once the lock is fixed' in prompt

    options = dedupe_call.kwargs["options"]
    for attr in ("resume", "continue_conversation", "session_id", "fork_session"):
        assert not hasattr(options, attr)


@pytest.mark.asyncio
async def test_thread_matched_findings_bypass_dedupe() -> None:
    """A finding the title matcher ties to a thread stays on the deterministic
    skip / defect-persists / dispute path in post_review, so it is neither sent
    to the dedupe session nor dropped by it."""
    own_thread = _thread("\U0001f41b **Division by zero**\n\ny divides by zero", author=REVIEWER_LOGIN)
    dedupe = _result({"duplicates": [
        {"id": 0, "existing": "T0", "reason": "same thread"},
    ]})
    result, mock_query = await _run(_host(threads=[own_thread]), _review(), dedupe)

    prompt = mock_query.await_args_list[1].kwargs["prompt"]
    assert "Division by zero" not in prompt.split("## Existing feedback")[0]
    assert "### Finding 0" in prompt and "### Finding 1" not in prompt
    # id 0 in the dedupe call is the *second* finding (the only candidate).
    assert [f.title for f in result.findings] == ["Division by zero"]
    assert [d.finding.title for d in result.duplicates] == ["Lock never acquired"]


@pytest.mark.asyncio
async def test_all_findings_thread_matched_skips_session() -> None:
    threads = [
        _thread("\U0001f41b **Division by zero**", author=REVIEWER_LOGIN),
        _thread("\U0001f41b **Lock never acquired**", line=3, author=REVIEWER_LOGIN),
    ]
    result, mock_query = await _run(_host(threads=threads), _review())

    assert mock_query.await_count == 1
    assert len(result.findings) == 2


@pytest.mark.asyncio
async def test_no_existing_feedback_skips_session() -> None:
    result, mock_query = await _run(_host(reviews=["  "], comments=[""]), _review())

    assert mock_query.await_count == 1
    assert len(result.findings) == 2
    assert result.duplicates == []


@pytest.mark.asyncio
async def test_unknown_or_malformed_entries_keep_findings() -> None:
    dedupe = _result({"duplicates": [
        {"id": 0, "existing": "T9", "reason": "no such item"},
        {"id": 1, "existing": "", "reason": "missing"},
        {"id": "x", "existing": "T0"},
        {"id": True, "existing": "T0"},
        {"id": 7, "existing": "T0"},  # out of range
    ]})
    result, _ = await _run(_host(threads=[HUMAN_THREAD]), _review(), dedupe)

    assert len(result.findings) == 2
    assert result.duplicates == []


@pytest.mark.asyncio
async def test_session_failure_keeps_findings(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="answerable"):
        result, mock_query = await _run(
            _host(threads=[HUMAN_THREAD]), _review(), RuntimeError("SDK down"),
        )

    assert mock_query.await_count == 2
    assert len(result.findings) == 2
    assert result.tokens_used == 1000
    assert "Dedupe session failed" in caplog.text


@pytest.mark.asyncio
async def test_unparseable_response_keeps_findings() -> None:
    garbage = QueryResult(response="no idea", usage=QueryUsage(total_tokens=3))
    result, _ = await _run(_host(threads=[HUMAN_THREAD]), _review(), garbage, garbage)

    assert len(result.findings) == 2
    assert result.tokens_used == 1006
    assert result.unusable == ["dedupe"]


@pytest.mark.asyncio
async def test_disallowed_tool_in_dedupe_is_not_swallowed() -> None:
    with pytest.raises(DisallowedToolError):
        await _run(_host(threads=[HUMAN_THREAD]), _review(), DisallowedToolError("Bash"))


@pytest.mark.asyncio
async def test_feedback_fetch_failure_keeps_findings() -> None:
    host = _host()
    host.get_pr_review_threads.side_effect = RuntimeError("gh down")
    result, mock_query = await _run(host, _review())

    assert mock_query.await_count == 1
    assert len(result.findings) == 2


@pytest.mark.asyncio
async def test_dedupe_disabled_fetches_nothing() -> None:
    host = _host(threads=[HUMAN_THREAD])
    result, mock_query = await _run(host, _review(), dedupe=False)

    assert mock_query.await_count == 1
    host.get_pr_review_threads.assert_not_called()
    assert len(result.findings) == 2


@pytest.mark.asyncio
async def test_usage_summed() -> None:
    result, _ = await _run(
        _host(threads=[HUMAN_THREAD]), _review(),
        _result({"duplicates": []}, tokens=200, cost=0.02),
    )
    assert result.tokens_used == 1200
    assert result.cost_usd == pytest.approx(0.07)


@pytest.mark.asyncio
async def test_runs_after_verification_on_its_output() -> None:
    """Verify first, then dedupe what survived (with revisions applied)."""
    # Reported as a suggestion, which a match to the reviewer's own review
    # body may drop while that body's *Additional findings* line for it
    # blocks (a bug matching one would still be posted, even one the
    # verifier revised down).
    review = _result({"summary": "s", "findings": [
        FINDINGS[0], {**FINDINGS[1], "severity": "suggestion"},
    ]})
    verify = _result({"verdicts": [
        {"id": 0, "verdict": "refuted", "reason": "x is never 0"},
        {"id": 1, "verdict": "revised",
         "revised": {"title": "Lock is None", "severity": "nit"}},
    ]})
    dedupe = _result({"duplicates": [
        {"id": 0, "existing": "R0", "reason": "other bot said so"},
    ]})
    earlier = ReviewFinding(
        file="app/a.py", line=3, severity="suggestion", title="Lock never acquired",
        description="lock is never initialised", fix_plan="",
    )
    line = (
        f"- {_overflow_fingerprint(earlier)} **app/a.py:3** [suggestion] — "
        "Lock never acquired: lock is never initialised"
    )
    host = _host(reviews=[f"s\n\n{_OVERFLOW_SENTINEL_OPEN}\n{line}\n{_OVERFLOW_SENTINEL_CLOSE}"])
    result, mock_query = await _run(host, review, verify, dedupe, verify=True)

    assert mock_query.await_count == 3
    prompt = mock_query.await_args_list[2].kwargs["prompt"]
    assert "Lock is None" in prompt and "Division by zero" not in prompt
    assert result.findings == []
    assert [r.finding.title for r in result.refuted] == ["Division by zero"]
    assert [d.finding.title for d in result.duplicates] == ["Lock is None"]
    assert result.duplicates[0].existing == "R0 (review summary)"


@pytest.mark.asyncio
async def test_bug_the_verifier_revised_down_survives_a_summary_match() -> None:
    """A bug the verifier revised to a suggestion still blocks as a bug
    (gate_severity), so repeating a review summary does not drop it."""
    verify = _result({"verdicts": [
        {"id": 0, "verdict": "refuted", "reason": "x is never 0"},
        {"id": 1, "verdict": "revised",
         "revised": {"title": "Lock is None", "severity": "suggestion"}},
    ]})
    dedupe = _result({"duplicates": [
        {"id": 0, "existing": "R0", "reason": "other bot said so"},
    ]})
    host = _host(reviews=["lock is never initialised"])
    result, _ = await _run(host, _review(), verify, dedupe, verify=True)

    assert [(f.title, f.severity, f.reported_severity) for f in result.findings] == [
        ("Lock is None", "suggestion", "bug"),
    ]
    assert result.duplicates == []


@pytest.mark.asyncio
async def test_finding_with_a_similar_title_is_left_to_the_session() -> None:
    """Shared words don't settle it: the session sees the finding and decides."""
    own_thread = _thread("\U0001f41b **Lock never released**\n\nd", line=3)
    result, mock_query = await _run(
        _host(threads=[own_thread]), _review(), _result({"duplicates": []}),
    )
    prompt = mock_query.await_args_list[1].kwargs["prompt"]
    assert "Lock never acquired" in prompt.split("## Existing feedback")[0]
    assert "Lock never acquired" in [f.title for f in result.findings]


def test_long_items_are_clipped_and_budget_enforced(
    caplog: pytest.LogCaptureFixture,
) -> None:
    host = _host(comments=["x" * (_DEDUPE_ITEM_CHARS * 3)] * 50)
    reviewer = PRReviewer("owner/repo", code_host=host)
    items = reviewer._collect_existing_feedback(1, [])

    assert len(items) == 50
    assert all(len(text) < _DEDUPE_ITEM_CHARS + 100 for _, _, text in items)
    assert "clipped" in items[0][2]

    with caplog.at_level(logging.WARNING, logger="answerable"):
        rendered = PRReviewer._format_existing_feedback(items)
    assert "more existing item(s) omitted due to size limits" in rendered
    # The newest are kept, in their own order.
    assert "### C0 " not in rendered
    assert rendered.index("### C48 ") < rendered.index("### C49 ")
    assert "Dedupe context budget reached" in caplog.text


@pytest.mark.asyncio
async def test_a_full_context_keeps_the_open_threads_in_the_findings_files() -> None:
    """On a long pull request, the threads a finding most likely repeats are
    shown, whatever their place in the list."""
    filler = "x" * (_DEDUPE_ITEM_CHARS * 2)
    threads = [
        _thread("OPEN-HERE-OLD", author="alice"),
        *(_thread(f"RESOLVED-ELSEWHERE-{n} {filler}", author="alice", path="app/z.py", resolved=True)
          for n in range(40)),
        _thread("RESOLVED-HERE", author="alice", resolved=True, replies=("REPLY-HERE",)),
        _thread("OPEN-ELSEWHERE", author="alice", path="app/z.py"),
        _thread("OPEN-HERE-NEW", author="alice"),
    ]
    host = _host(threads=threads, comments=["A-COMMENT"])
    _, mock_query = await _run(host, _review(), _result({"duplicates": []}))

    shown = mock_query.await_args_list[1].kwargs["prompt"].split("## Existing feedback")[1]
    wanted = ["OPEN-HERE-OLD", "RESOLVED-HERE", "REPLY-HERE", "OPEN-ELSEWHERE", "OPEN-HERE-NEW", "A-COMMENT"]
    # All there, in the order of the list.
    assert sorted(wanted, key=shown.index) == wanted
    # Only resolved threads elsewhere are left out, the oldest first.
    assert "RESOLVED-ELSEWHERE-0 " not in shown
    assert "RESOLVED-ELSEWHERE-39 " in shown
    assert "more existing item(s) omitted due to size limits" in shown


def _shown(reviewer: PRReviewer, threads: list[ReviewThread]) -> list[str]:
    """The ids the dedupe session is shown for a finding in app/a.py."""
    feedback = reviewer._existing_feedback(1, threads)
    ranks = reviewer._dedupe_ranks(feedback, {"app/a.py"})
    text = PRReviewer._format_existing_feedback(feedback.items, reviewer.fence, ranks)
    return re.findall(r"^### (\S+) \u2014", text, re.MULTILINE)


def test_dedupe_ranks_order_every_kind_of_item() -> None:
    threads = [
        _make(path="app/a.py"), _make(path="app/a.py", resolved=True),
        _make(path="app/z.py"), _make(path="app/z.py", resolved=True),
        # The pull request's author's own thread and reply: context only.
        _make(path="app/a.py", by=PR_AUTHOR),
    ]
    threads[1].add_reply("a reply", written(MAINTAINER))
    threads[1].add_reply("the author's reply", written(PR_AUTHOR))
    threads[2].add_reply("a reply", written(MAINTAINER))
    host = _host(comments=["a comment"])
    host.get_pr_reviews = MagicMock(return_value=[
        ReviewRecord(body=LISTING, by=written(REVIEWER)), ReviewRecord(body="own", by=written(REVIEWER)),
        # Only the reviewer's own list counts as one.
        ReviewRecord(body=LISTING, by=written(MAINTAINER)),
        ReviewRecord(body="the author's", by=written(PR_AUTHOR)),
    ])
    reviewer = PRReviewer("owner/repo", code_host=host)
    feedback = reviewer._existing_feedback(1, threads)
    assert reviewer._dedupe_ranks(feedback, {"app/a.py"}) == {
        "T0": 0, "T1": 1, "R0": 2, "T2": 3, "R1": 4, "R2": 4, "P1.0": 5, "C0": 6, "T3": 7, "P2.0": 8,
        # No duplicate targets: after every one that is, in the same order.
        "X1": 9, "X2": 13, "X0": 14,
    }


@pytest.mark.parametrize("by", [MAINTAINER, PR_AUTHOR])
def test_replies_never_push_out_the_threads_they_are_on(by: Actor) -> None:
    threads = [_make(path="app/a.py") for _ in range(4)]
    for _ in range(40):
        threads[-1].add_reply("x" * _DEDUPE_ITEM_CHARS, written(by))
    shown = _shown(PRReviewer("owner/repo", code_host=_host()), threads)
    assert shown[:4] == ["T0", "T1", "T2", "T3"]
    assert 4 < len(shown) < 44


@pytest.mark.parametrize("path", ["app/a.py", "app/z.py"])
@pytest.mark.parametrize("size", range(500, 1900, 100))
def test_a_reply_is_never_shown_without_its_thread(path: str, size: int) -> None:
    threads = [_make(path=path, resolved=True) for _ in range(30)]
    for thread in threads:
        thread.body = "y" * 620
        for _ in range(2):
            thread.add_reply("x" * size, written(MAINTAINER))
    shown = _shown(PRReviewer("owner/repo", code_host=_host()), threads)
    assert len(shown) < 90
    assert {f"T{item[1:].split('.')[0]}" for item in shown if item[0] == "P"} <= set(shown)


def test_nothing_else_pushes_out_the_reviewers_list_of_findings() -> None:
    """Later summaries, comments and threads in other files go first."""
    long = "x" * _DEDUPE_ITEM_CHARS
    host = _host(comments=[long] * 40)
    host.get_pr_reviews = MagicMock(return_value=[
        ReviewRecord(body=LISTING, by=written(REVIEWER)),
        *(ReviewRecord(body=long, by=written(REVIEWER)) for _ in range(40)),
    ])
    threads = [_make(path="app/a.py"), *(_make(path="app/z.py") for _ in range(40))]
    for thread in threads[1:]:
        thread.body = long
    shown = _shown(PRReviewer("owner/repo", code_host=host), threads)
    assert "T0" in shown and "R0" in shown
    assert not any(item in shown for item in ("T1", "R1", "C0"))


def test_what_is_no_duplicate_target_never_pushes_out_what_is() -> None:
    threads = [_make(path="app/a.py"), *(_make(path="app/a.py", by=PR_AUTHOR) for _ in range(40))]
    for thread in threads[1:]:
        thread.body = "x" * _DEDUPE_ITEM_CHARS
    shown = _shown(PRReviewer("owner/repo", code_host=_host(comments=["a comment"])), threads)
    assert shown[0] == "T0" and shown[-1] == "C0"
    assert {item[0] for item in shown[1:-1]} == {"X"}


def test_items_within_the_budget_are_all_shown_in_order() -> None:
    items = [(f"C{n}", "conversation comment", f"text {n}") for n in range(3)]
    ranks = {"C0": 4, "C1": 0, "C2": 2}
    fence = PRReviewer("owner/repo", code_host=_host()).fence
    assert PRReviewer._format_existing_feedback(items, fence, ranks) == (
        PRReviewer._format_existing_feedback(items, fence)
    )


def test_parse_review_threads_reads_line_and_author() -> None:
    nodes = [
        _thread("a", line=12, author="bob"),
        {"id": "T", "comments": {"nodes": [
            {"databaseId": 2, "path": "b.py", "body": "b", "line": None,
             "originalLine": 7, "author": None},
        ]}},
    ]
    first, second = PRReviewer._parse_review_threads(nodes)
    assert (first.line, first.author) == (12, "bob")
    assert (second.line, second.author) == (7, "")
