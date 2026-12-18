"""Session caps and model controls in PRReviewer — CodeHost and SDK calls are mocked.

A cap in the review (or a part of a split review) ends the review; a cap in
verification, dedupe or the fix check keeps what the pass had and marks the
result incomplete.  Each pass gets its model from the session plan.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from hosts import trusted

from answerable.caps import SessionCapError
from answerable.prompt import (
    CODE_REVIEW_PROMPT,
    DEDUPE_FINDINGS_PROMPT,
    FIX_CHECK_PROMPT,
    VERIFY_FINDINGS_PROMPT,
)
from answerable.review import PRReviewer, ReviewResult
from answerable.sdk import REVIEW_MODEL, QueryOptions, QueryResult, QueryUsage
from answerable.sessions import SetupError
from answerable.settings import Settings


def _file(path: str, lines: int = 8) -> str:
    body = "".join(f"+{path}_{i}\n" for i in range(lines))
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1,0 +1,{lines} @@\n{body}"


A, B = _file("a.py"), _file("b.py")
AI_ROOT = "\U0001f41b **Division by zero**\n\ny divides by zero"


def _kind(prompt: str) -> str:
    for kind, template in (
        ("review", CODE_REVIEW_PROMPT), ("verify", VERIFY_FINDINGS_PROMPT),
        ("dedupe", DEDUPE_FINDINGS_PROMPT), ("fix", FIX_CHECK_PROMPT),
    ):
        if prompt.startswith(template.split("\n", 1)[0]):
            return kind
    return "other"


def _answer(data: object, cost: float = 0.01) -> QueryResult:
    return QueryResult(response=json.dumps(data), usage=QueryUsage(total_tokens=1, total_cost_usd=cost))


def _findings(*paths: str) -> QueryResult:
    return _answer({"summary": "s", "findings": [
        {"file": p, "line": 1, "severity": "bug", "title": f"{p} defect", "description": "d", "fix_plan": "f"}
        for p in paths
    ]})


def _host(diff: str = A, threads: list[dict[str, Any]] | None = None) -> MagicMock:
    host = MagicMock()
    host.get_pr_diff.return_value = diff
    host.get_pr_info.return_value = {"title": "T", "body": ""}
    host.get_pr_review_threads.return_value = threads or []
    host.get_pr_review_bodies.return_value = ["An earlier review summary"]
    host.get_pr_comment_bodies.return_value = []
    host.list_issues.return_value = []
    return trusted(host)


def _thread(thread_id: str = "T1", path: str = "a.py") -> dict[str, Any]:
    root = {"databaseId": 1, "path": path, "body": AI_ROOT, "line": 2, "author": {"login": "github-actions"}}
    return {"id": thread_id, "isResolved": False, "isOutdated": False, "comments": {"nodes": [root]}}


async def _review(
    respond: Callable[[str, str], object],
    *,
    host: MagicMock | None = None,
    settings: Settings | None = None,
    **kwargs: Any,
) -> tuple[ReviewResult, list[tuple[str, QueryOptions]]]:
    """Run a review; return the result and ``(pass, options)`` per query, in order."""
    reviewer = PRReviewer("owner/repo", code_host=host or _host(), settings=settings, **kwargs)
    calls: list[tuple[str, QueryOptions]] = []

    async def fake_query(*, prompt: str, options: QueryOptions) -> object:
        kind = _kind(prompt)
        calls.append((kind, options))
        reply = respond(kind, prompt)
        if isinstance(reply, BaseException):
            raise reply
        return reply

    with patch("answerable.review.query", new_callable=AsyncMock, side_effect=fake_query):
        result = await reviewer.review(7)
    return result, calls


def _cap_in(target: str, default: Callable[[str, str], object]) -> Callable[[str, str], object]:
    def respond(kind: str, prompt: str) -> object:
        if kind == target:
            return SessionCapError("turns")
        return default(kind, prompt)
    return respond


def _normal(kind: str, prompt: str) -> object:
    if kind == "review":
        return _findings("b.py" if "+b.py_0" in prompt else "a.py")
    if kind == "verify":
        return _answer({"verdicts": [{"id": 0, "verdict": "refuted", "reason": "no"}]})
    if kind == "dedupe":
        return _answer({"duplicates": []})
    if kind == "fix":
        return _answer({"verdicts": [{"id": 0, "verdict": "fixed", "reason": "gone"}]})
    raise AssertionError(kind)


class TestCapInTheReview:
    @pytest.mark.asyncio
    async def test_propagates_and_is_not_asked_again(self) -> None:
        with pytest.raises(SessionCapError) as exc:
            await _review(_cap_in("review", _normal), verify_findings=False, dedupe_findings=False)
        assert exc.value.kind == "turns"

    @pytest.mark.asyncio
    async def test_in_one_part_of_a_split_review_ends_the_review(self) -> None:
        def respond(kind: str, prompt: str) -> object:
            if kind == "review" and "+b.py_0" in prompt:
                return SessionCapError("budget")
            return _normal(kind, prompt)

        with pytest.raises(SessionCapError):
            await _review(
                respond, host=_host(A + B), max_shards=2, max_diff_chars=max(len(A), len(B)) + 5,
                verify_findings=False, dedupe_findings=False, resolve_fixed=False,
            )


class TestCapAfterTheReview:
    @pytest.mark.asyncio
    async def test_verification_keeps_every_finding(self) -> None:
        result, calls = await _review(
            _cap_in("verify", _normal), dedupe_findings=False, resolve_fixed=False,
        )
        assert [f.title for f in result.findings] == ["a.py defect"]
        assert result.refuted == []
        assert result.incomplete == ["verification"]
        assert result.unusable == []
        assert [kind for kind, _ in calls] == ["review", "verify"]  # not asked again

    @pytest.mark.asyncio
    async def test_dedupe_keeps_every_finding(self) -> None:
        result, _ = await _review(_cap_in("dedupe", _normal), verify_findings=False, resolve_fixed=False)
        assert [f.title for f in result.findings] == ["a.py defect"]
        assert result.duplicates == []
        assert result.incomplete == ["dedupe"]

    @pytest.mark.asyncio
    async def test_fix_check_resolves_nothing(self) -> None:
        result, _ = await _review(
            _cap_in("fix", _normal), host=_host(threads=[_thread()]),
            verify_findings=False, dedupe_findings=False,
        )
        assert result.fixed == []
        assert result.incomplete == ["fix check"]

    @pytest.mark.asyncio
    async def test_split_review_merges_incomplete_passes_once(self) -> None:
        threads = [_thread("T1", "a.py"), _thread("T2", "b.py")]
        result, calls = await _review(
            lambda kind, prompt: SessionCapError("timeout") if kind in ("verify", "fix") else _normal(kind, prompt),
            host=_host(A + B, threads), max_shards=2, max_diff_chars=max(len(A), len(B)) + 5,
            dedupe_findings=False,
        )
        assert sorted(f.title for f in result.findings) == ["a.py defect", "b.py defect"]
        assert result.fixed == []
        assert result.incomplete == ["verification", "fix check"]
        # Sessions that start together split the budget.
        assert {kind: options.budget_share for kind, options in calls} == {"review": 2, "verify": 2, "fix": 2}

    @pytest.mark.asyncio
    async def test_without_a_cap_nothing_is_incomplete(self) -> None:
        result, _ = await _review(_normal, host=_host(threads=[_thread()]))
        assert result.incomplete == []


class TestModelsPerPass:
    @pytest.mark.asyncio
    async def test_defaults_are_the_built_in_model_and_effort(self) -> None:
        _, calls = await _review(_normal, host=_host(threads=[_thread()]))
        assert [kind for kind, _ in calls] == ["review", "verify", "fix"]
        for _, options in calls:
            assert (options.model, options.effort, options.fallback_model) == (REVIEW_MODEL, "high", None)
            assert (options.max_turns, options.timeout_seconds, options.budget, options.env) == (None, None, None, None)

    @pytest.mark.asyncio
    async def test_light_model_serves_dedupe_only(self) -> None:
        settings = Settings({
            "model": "main-model", "light_model": "light-model", "fallback_model": "spare-model",
            "effort": "xhigh", "max_turns": 30, "session_timeout_minutes": 2,
        })

        def respond(kind: str, prompt: str) -> object:
            if kind == "verify":
                return _answer({"verdicts": [{"id": 0, "verdict": "confirmed", "reason": "yes"}]})
            return _normal(kind, prompt)

        _, calls = await _review(respond, host=_host(threads=[_thread("T9", "c.py")]), settings=settings)
        models = {kind: options.model for kind, options in calls}
        assert models == {"review": "main-model", "verify": "main-model", "dedupe": "light-model", "fix": "main-model"}
        for _, options in calls:
            assert options.fallback_model == "spare-model"
            assert (options.effort, options.max_turns, options.timeout_seconds) == ("xhigh", 30, 120.0)

    @pytest.mark.asyncio
    async def test_budget_reaches_every_session(self) -> None:
        reviewer_settings = Settings({"max_cost_usd": 5.0})
        _, calls = await _review(_normal, settings=reviewer_settings, dedupe_findings=False, resolve_fixed=False)
        budgets = {id(options.budget) for _, options in calls}
        assert len(budgets) == 1
        assert calls[0][1].budget is not None and calls[0][1].budget.limit == 5.0

    def test_setup_errors_wait_for_the_first_session(self) -> None:
        # The replies audit builds a reviewer too, and starts no session.
        reviewer = PRReviewer("owner/repo", code_host=_host(), settings=Settings({"provider": "bedrock"}))
        with pytest.raises(SetupError, match="needs the model setting"):
            _ = reviewer.sessions

    def test_github_host_reaches_the_client(self) -> None:
        with patch("answerable.review.GitHubClient") as client:
            PRReviewer("owner/repo", settings=Settings({"github_host": "ghe.example.com"}))
        assert client.call_args.kwargs["host"] == "ghe.example.com"
        with patch("answerable.review.GitHubClient") as client:
            PRReviewer("owner/repo")
        assert client.call_args.kwargs["host"] is None
