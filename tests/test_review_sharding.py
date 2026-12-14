"""PRReviewer with ``max_shards`` > 1 — CodeHost and SDK calls are mocked."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from answerable.prompt import CODE_REVIEW_PROMPT, FIX_CHECK_PROMPT, VERIFY_FINDINGS_PROMPT
from answerable.review import PRReviewer, ReviewResult
from answerable.sdk import QueryResult, QueryUsage


def _file(path: str, lines: int = 8) -> str:
    body = "".join(f"+{path}_{i}\n" for i in range(lines))
    return (
        f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
        f"@@ -1,0 +1,{lines} @@\n{body}"
    )


A, B = _file("a.py"), _file("b.py")
DIFF = A + B
# Fits either file but not both: two shards.
BUDGET = max(len(A), len(B)) + 5

AI_ROOT = "\U0001f41b **Division by zero**\n\ny divides by zero"


def _kind(prompt: str) -> str:
    for kind, template in (
        ("review", CODE_REVIEW_PROMPT), ("verify", VERIFY_FINDINGS_PROMPT),
        ("fix", FIX_CHECK_PROMPT),
    ):
        if prompt.startswith(template.split("\n", 1)[0]):
            return kind
    return "other"


def _part(prompt: str) -> int:
    """Which diff part *prompt* carries (0 = a.py's, 1 = b.py's)."""
    in_a, in_b = "+a.py_0" in prompt, "+b.py_0" in prompt
    assert in_a != in_b, "each sharded prompt carries exactly one part's diff"
    return 0 if in_a else 1


def _result(data: object, tokens: int = 100, cost: float | None = 0.01) -> QueryResult:
    return QueryResult(
        response=json.dumps(data), usage=QueryUsage(total_tokens=tokens, total_cost_usd=cost),
    )


def _finding(path: str, title: str) -> dict[str, Any]:
    return {"file": path, "line": 1, "severity": "bug", "title": title,
            "description": "d", "fix_plan": "f"}


def _host(diff: str = DIFF, threads: list[dict[str, Any]] | None = None) -> MagicMock:
    host = MagicMock()
    host.get_pr_diff.return_value = diff
    host.get_pr_info.return_value = {"title": "T", "body": ""}
    host.get_pr_review_threads.return_value = threads or []
    host.list_issues.return_value = []
    return host


def _node(thread_id: str, path: str, line: int = 2) -> dict[str, Any]:
    root = {"databaseId": 1, "path": path, "body": AI_ROOT, "line": line,
            "author": {"login": "github-actions"}}
    return {"id": thread_id, "isResolved": False, "isOutdated": False,
            "comments": {"nodes": [root]}}


async def _run(
    respond: Callable[[str, str], object],
    *,
    host: MagicMock | None = None,
    max_shards: int = 2,
    verify: bool = False,
    resolve_fixed: bool = False,
    dedupe: bool = False,
) -> tuple[ReviewResult, AsyncMock]:
    reviewer = PRReviewer(
        "owner/repo", code_host=host or _host(), max_diff_chars=BUDGET,
        max_shards=max_shards, verify_findings=verify, dedupe_findings=dedupe,
        resolve_fixed=resolve_fixed,
    )

    async def fake_query(*, prompt: str, options: object) -> object:
        reply = respond(_kind(prompt), prompt)
        if isinstance(reply, BaseException):
            raise reply
        return reply

    with patch("answerable.review.query", new_callable=AsyncMock) as mock_query:
        mock_query.side_effect = fake_query
        result = await reviewer.review(7)
    return result, mock_query


def _prompts(mock_query: AsyncMock, kind: str) -> list[str]:
    return [c.kwargs["prompt"] for c in mock_query.call_args_list if _kind(c.kwargs["prompt"]) == kind]


def _review_reply(prompt: str) -> QueryResult:
    part = _part(prompt)
    path = "a.py" if part == 0 else "b.py"
    return _result({"summary": f"s{part}", "findings": [
        _finding(path, f"{path} one"), _finding(path, f"{path} two"),
    ]}, tokens=100 + part)


# ------------------------------------------------------------------
# Unsharded paths stay as they were
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_max_shards_one_keeps_single_truncated_query() -> None:
    result, mock_query = await _run(
        lambda kind, p: _result({"summary": "s", "findings": []}), max_shards=1,
    )
    reviewer = PRReviewer("o/r", code_host=_host(), max_diff_chars=BUDGET)
    expected = CODE_REVIEW_PROMPT.format(
        pr_title="T", pr_body="(no description)", diff=reviewer._truncate_diff(DIFF),
    )
    assert mock_query.call_count == 1
    assert mock_query.call_args.kwargs["prompt"] == expected
    assert "[1 file(s) omitted due to size limits]" in expected
    assert result.summary == "s"


@pytest.mark.asyncio
async def test_diff_fitting_one_shard_makes_one_query() -> None:
    reply = _result({"summary": "s", "findings": []})
    reviewer = PRReviewer(
        "o/r", code_host=_host(), max_diff_chars=len(DIFF), max_shards=4,
        verify_findings=False, dedupe_findings=False, resolve_fixed=False,
    )
    with patch("answerable.review.query", new_callable=AsyncMock) as mock_query:
        mock_query.return_value = reply
        result = await reviewer.review(7)
    assert mock_query.call_count == 1
    assert mock_query.call_args.kwargs["prompt"] == CODE_REVIEW_PROMPT.format(
        pr_title="T", pr_body="(no description)", diff=DIFF,
    )
    assert result.summary == "s"


@pytest.mark.asyncio
async def test_max_files_bounds_each_shard() -> None:
    """``max_files`` reaches the packer: a char budget fitting both files still shards."""
    reviewer = PRReviewer(
        "o/r", code_host=_host(), max_diff_chars=len(DIFF) * 2, max_files=1,
        max_shards=2, verify_findings=False, dedupe_findings=False, resolve_fixed=False,
    )
    with patch("answerable.review.query", new_callable=AsyncMock) as mock_query:
        mock_query.side_effect = lambda *, prompt, options: _review_reply(prompt)
        await reviewer.review(7)
    prompts = _prompts(mock_query, "review")
    assert len(prompts) == 2
    assert sorted(_part(p) for p in prompts) == [0, 1]


# ------------------------------------------------------------------
# Sharded review
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sharded_review_merges_findings_in_order_and_sums_usage() -> None:
    result, mock_query = await _run(lambda kind, p: _review_reply(p))
    prompts = _prompts(mock_query, "review")
    assert len(prompts) == 2
    assert mock_query.call_count == 2
    assert sorted(_part(p) for p in prompts) == [0, 1]
    by_part = {_part(p): p for p in prompts}
    assert (
        "[Diff part 1 of 2. Other parts of this PR are reviewed separately; "
        "files in other parts: b.py]\n" + A
    ) in by_part[0]
    assert "[Diff part 2 of 2. Other parts of this PR are reviewed separately; files in other parts: a.py]" in by_part[1]
    assert [f.title for f in result.findings] == ["a.py one", "a.py two", "b.py one", "b.py two"]
    assert result.tokens_used == 201
    assert result.cost_usd == pytest.approx(0.02)
    assert result.summary == "Part 1 of 2: s0\n\nPart 2 of 2: s1"
    assert result.diff == DIFF


@pytest.mark.asyncio
async def test_sharded_cost_none_only_when_every_shard_cost_none() -> None:
    def respond(kind: str, prompt: str) -> QueryResult:
        part = _part(prompt)
        return _result({"summary": "", "findings": []}, cost=None if part == 0 else 0.5)

    result, _ = await _run(respond)
    assert result.cost_usd == 0.5

    result, _ = await _run(lambda k, p: _result({"findings": []}, cost=None))
    assert result.cost_usd is None


@pytest.mark.asyncio
async def test_unparseable_shard_contributes_no_findings(caplog: pytest.LogCaptureFixture) -> None:
    def respond(kind: str, prompt: str) -> QueryResult:
        if _part(prompt) == 0:
            return QueryResult(response="not json", usage=QueryUsage(total_tokens=7))
        return _review_reply(prompt)

    with caplog.at_level(logging.WARNING, logger="answerable"):
        result, _ = await _run(respond)
    assert [f.title for f in result.findings] == ["b.py one", "b.py two"]
    assert result.summary == "Part 1 of 2: (review response could not be parsed)\n\nPart 2 of 2: s1"
    assert result.tokens_used == 108
    assert "Failed to parse review JSON for diff part 1 of 2" in caplog.text


@pytest.mark.asyncio
async def test_shard_query_raising_propagates() -> None:
    def respond(kind: str, prompt: str) -> object:
        if _part(prompt) == 1:
            return RuntimeError("boom")
        return _review_reply(prompt)

    with pytest.raises(RuntimeError, match="boom"):
        await _run(respond)


# ------------------------------------------------------------------
# Per-shard verification
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_verify_runs_per_shard_with_own_findings_and_diff() -> None:
    def respond(kind: str, prompt: str) -> object:
        if kind == "review":
            return _review_reply(prompt)
        part = _part(prompt)
        if part == 0:
            # Refute "a.py one"; confirm "a.py two".
            return _result({"verdicts": [
                {"id": 0, "verdict": "refuted", "reason": "guarded"},
                {"id": 1, "verdict": "confirmed", "reason": "ok"},
            ]}, tokens=10)
        return _result({"verdicts": [
            {"id": 0, "verdict": "revised", "reason": "sharper",
             "revised": {"title": "b.py one (revised)"}},
            {"id": 1, "verdict": "confirmed", "reason": "ok"},
        ]}, tokens=20)

    result, mock_query = await _run(respond, verify=True)
    verifies = _prompts(mock_query, "verify")
    assert len(verifies) == 2
    by_part = {_part(p): p for p in verifies}
    assert "a.py one" in by_part[0]
    assert "b.py one" not in by_part[0]
    assert "b.py one" in by_part[1]
    assert "a.py one" not in by_part[1]
    assert "[Diff part 1 of 2." in by_part[0]
    assert [f.title for f in result.findings] == ["a.py two", "b.py one (revised)", "b.py two"]
    assert [r.finding.title for r in result.refuted] == ["a.py one"]
    assert [r.original.title for r in result.revised] == ["b.py one"]
    assert result.tokens_used == 201 + 30


@pytest.mark.asyncio
async def test_verify_skips_shard_without_findings_and_fails_open_per_shard() -> None:
    def respond(kind: str, prompt: str) -> object:
        part = _part(prompt)
        if kind == "review":
            if part == 0:
                return _result({"summary": "", "findings": []})
            return _review_reply(prompt)
        return RuntimeError("verifier down")

    result, mock_query = await _run(respond, verify=True)
    assert len(_prompts(mock_query, "verify")) == 1
    assert [f.title for f in result.findings] == ["b.py one", "b.py two"]


@pytest.mark.asyncio
async def test_one_shard_verifier_failing_keeps_only_that_shards_findings() -> None:
    def respond(kind: str, prompt: str) -> object:
        if kind == "review":
            return _review_reply(prompt)
        if _part(prompt) == 0:
            return RuntimeError("verifier down")
        return _result({"verdicts": [
            {"id": 0, "verdict": "refuted", "reason": "no"},
            {"id": 1, "verdict": "refuted", "reason": "no"},
        ]})

    result, _ = await _run(respond, verify=True)
    assert [f.title for f in result.findings] == ["a.py one", "a.py two"]
    assert [r.finding.title for r in result.refuted] == ["b.py one", "b.py two"]


@pytest.mark.asyncio
async def test_dedupe_runs_once_over_all_findings() -> None:
    with patch.object(PRReviewer, "_dedupe", new_callable=AsyncMock) as dedupe:
        result, _ = await _run(lambda k, p: _review_reply(p), dedupe=True)
    dedupe.assert_awaited_once()
    assert dedupe.await_args.args[1] is result
    assert len(result.findings) == 4


# ------------------------------------------------------------------
# Per-shard fix check
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fix_check_routes_threads_to_their_shard() -> None:
    host = _host(threads=[
        _node("T_a", "a.py"), _node("T_b", "b.py"), _node("T_gone", "gone.py"),
    ])

    def respond(kind: str, prompt: str) -> object:
        if kind == "review":
            return _result({"summary": "", "findings": []})
        if _part(prompt) == 0:
            return _result({"verdicts": [
                {"id": 0, "verdict": "fixed", "reason": "a fixed"},
                {"id": 1, "verdict": "fixed", "reason": "gone fixed"},
            ]}, tokens=5, cost=None)
        return _result({"verdicts": [{"id": 0, "verdict": "fixed", "reason": "b fixed"}]}, tokens=6)

    result, mock_query = await _run(respond, host=host, resolve_fixed=True)
    fixes = _prompts(mock_query, "fix")
    assert len(fixes) == 2
    by_part = {_part(p): p for p in fixes}
    assert "a.py:2" in by_part[0]
    assert "gone.py:2" in by_part[0]
    assert "b.py:2" not in by_part[0]
    assert "b.py:2" in by_part[1]
    assert "a.py:2" not in by_part[1]
    assert [f.thread.thread_id for f in result.fixed] == ["T_a", "T_gone", "T_b"]
    assert result.tokens_used == 200 + 11
    assert result.cost_usd == pytest.approx(0.03)


@pytest.mark.asyncio
async def test_fix_check_skips_shard_without_candidates() -> None:
    host = _host(threads=[_node("T_b", "b.py")])

    def respond(kind: str, prompt: str) -> object:
        if kind == "review":
            return _result({"summary": "", "findings": []})
        return _result({"verdicts": [{"id": 0, "verdict": "present", "reason": "still"}]})

    result, mock_query = await _run(respond, host=host, resolve_fixed=True)
    fixes = _prompts(mock_query, "fix")
    assert len(fixes) == 1
    assert _part(fixes[0]) == 1
    assert result.fixed == []


@pytest.mark.asyncio
async def test_fix_check_without_candidates_makes_no_call() -> None:
    result, mock_query = await _run(
        lambda k, p: _result({"summary": "", "findings": []}), resolve_fixed=True,
    )
    assert _prompts(mock_query, "fix") == []
    assert mock_query.call_count == 2
    assert result.fixed == []


def _split_file_diff() -> tuple[str, int]:
    """big.py with hunks at lines 1 and 500, each fitting a part on its own."""
    header = "diff --git a/big.py b/big.py\n--- a/big.py\n+++ b/big.py\n"
    early = "@@ -1,0 +1,4 @@\n" + "".join(f"+early{i}\n" for i in range(4))
    late = "@@ -500,0 +500,4 @@\n" + "".join(f"+late{i}\n" for i in range(4))
    return header + early + late, len(header) + max(len(early), len(late))


@pytest.mark.asyncio
@pytest.mark.parametrize(("line", "part"), [(501, 1), (2, 0), (300, 0), (None, 0)])
async def test_fix_check_routes_split_file_thread_by_line(line: int | None, part: int) -> None:
    diff, budget = _split_file_diff()
    node = _node("T_big", "big.py")
    node["comments"]["nodes"][0]["line"] = line
    reviewer = PRReviewer(
        "o/r", code_host=_host(diff=diff, threads=[node]), max_diff_chars=budget,
        max_shards=2, verify_findings=False, dedupe_findings=False, resolve_fixed=True,
    )

    async def fake_query(*, prompt: str, options: object) -> QueryResult:
        if _kind(prompt) == "review":
            return _result({"summary": "", "findings": []})
        return _result({"verdicts": [{"id": 0, "verdict": "fixed", "reason": "gone"}]})

    with patch("answerable.review.query", new_callable=AsyncMock) as mock_query:
        mock_query.side_effect = fake_query
        result = await reviewer.review(7)
    fixes = _prompts(mock_query, "fix")
    assert len(fixes) == 1
    # A line the diff shows goes to the part showing it; any other line
    # (or none) goes to the first part holding the file.
    shown = "+late0" if part == 1 else "+early0"
    hidden = "+early0" if part == 1 else "+late0"
    assert shown in fixes[0]
    assert hidden not in fixes[0]
    assert [f.thread.thread_id for f in result.fixed] == ["T_big"]


@pytest.mark.asyncio
async def test_fix_check_leaves_threads_of_unparsed_shard_open(
    caplog: pytest.LogCaptureFixture,
) -> None:
    host = _host(threads=[_node("T_a", "a.py"), _node("T_b", "b.py"), _node("T_gone", "gone.py")])

    def respond(kind: str, prompt: str) -> object:
        if kind == "review":
            if _part(prompt) == 1:
                return QueryResult(response="not json", usage=QueryUsage(total_tokens=1))
            return _result({"summary": "", "findings": []})
        return _result({"verdicts": [
            {"id": 0, "verdict": "fixed", "reason": "a fixed"},
            {"id": 1, "verdict": "fixed", "reason": "gone fixed"},
        ]})

    with caplog.at_level(logging.INFO, logger="answerable"):
        result, mock_query = await _run(respond, host=host, resolve_fixed=True)
    fixes = _prompts(mock_query, "fix")
    assert len(fixes) == 1
    assert _part(fixes[0]) == 0
    assert "b.py:2" not in fixes[0]
    assert [f.thread.thread_id for f in result.fixed] == ["T_a", "T_gone"]
    assert "Fix check left the thread in b.py open: the review of diff part 2" in caplog.text


@pytest.mark.asyncio
async def test_fix_check_orphans_stay_open_when_first_shard_unparsed() -> None:
    host = _host(threads=[_node("T_gone", "gone.py"), _node("T_b", "b.py")])

    def respond(kind: str, prompt: str) -> object:
        if kind == "review":
            if _part(prompt) == 0:
                return QueryResult(response="not json", usage=QueryUsage(total_tokens=1))
            return _result({"summary": "", "findings": []})
        return _result({"verdicts": [{"id": 0, "verdict": "fixed", "reason": "b fixed"}]})

    result, mock_query = await _run(respond, host=host, resolve_fixed=True)
    fixes = _prompts(mock_query, "fix")
    assert len(fixes) == 1
    assert _part(fixes[0]) == 1
    assert "gone.py" not in fixes[0]
    assert [f.thread.thread_id for f in result.fixed] == ["T_b"]


@pytest.mark.asyncio
async def test_fix_check_skipped_when_no_shard_parsed() -> None:
    host = _host(threads=[_node("T_a", "a.py"), _node("T_b", "b.py")])
    result, mock_query = await _run(
        lambda k, p: QueryResult(response="not json", usage=QueryUsage(total_tokens=1)),
        host=host, resolve_fixed=True,
    )
    assert _prompts(mock_query, "fix") == []
    host.get_pr_review_threads.assert_not_called()
    assert result.fixed == []


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["raise", "unparseable"])
async def test_fix_check_failure_in_one_shard_keeps_other_shards_fixes(failure: str) -> None:
    host = _host(threads=[_node("T_a", "a.py"), _node("T_b", "b.py")])

    def respond(kind: str, prompt: str) -> object:
        if kind == "review":
            return _result({"summary": "", "findings": []})
        if _part(prompt) == 0:
            if failure == "raise":
                return RuntimeError("fix-check down")
            return QueryResult(response="not json", usage=QueryUsage(total_tokens=3))
        return _result({"verdicts": [{"id": 0, "verdict": "fixed", "reason": "b fixed"}]})

    result, mock_query = await _run(respond, host=host, resolve_fixed=True)
    assert len(_prompts(mock_query, "fix")) == 2
    assert [f.thread.thread_id for f in result.fixed] == ["T_b"]


@pytest.mark.asyncio
async def test_shard_review_verify_and_fix_check_queries_run_concurrently() -> None:
    """Each phase's per-shard queries overlap: all start before any returns."""
    host = _host(threads=[_node("T_a", "a.py"), _node("T_b", "b.py")])
    reviewer = PRReviewer(
        "o/r", code_host=host, max_diff_chars=BUDGET, max_shards=2,
        verify_findings=True, dedupe_findings=False, resolve_fixed=True,
    )
    in_flight: dict[str, int] = {}
    peak: dict[str, int] = {}

    async def fake_query(*, prompt: str, options: object) -> QueryResult:
        kind = _kind(prompt)
        in_flight[kind] = in_flight.get(kind, 0) + 1
        peak[kind] = max(peak.get(kind, 0), in_flight[kind])
        # Yield so a concurrent sibling can start before this one returns.
        await asyncio.sleep(0)
        in_flight[kind] -= 1
        if kind == "review":
            return _review_reply(prompt)
        if kind == "verify":
            return _result({"verdicts": [
                {"id": 0, "verdict": "confirmed", "reason": "ok"},
                {"id": 1, "verdict": "confirmed", "reason": "ok"},
            ]})
        return _result({"verdicts": [{"id": 0, "verdict": "present", "reason": "still"}]})

    with patch("answerable.review.query", new_callable=AsyncMock) as mock_query:
        mock_query.side_effect = fake_query
        result = await reviewer.review(7)
    assert peak == {"review": 2, "verify": 2, "fix": 2}
    assert len(result.findings) == 4
