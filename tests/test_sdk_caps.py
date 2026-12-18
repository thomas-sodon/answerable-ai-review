"""query() under session caps, model controls and provider env — the SDK is mocked.

A cap is never retried and its cost is still counted.  Model names here are
placeholders: the SDK is never called.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from unittest.mock import AsyncMock, patch

import claude_agent_sdk
import pytest
from claude_agent_sdk import ClaudeAgentOptions, ResultError
from claude_agent_sdk.types import AssistantMessage, ResultMessage, SystemMessage, TextBlock, ToolUseBlock

from answerable.caps import RunBudget, SessionCapError
from answerable.sdk import DisallowedToolError, QueryOptions, RunStats, query, sdk_versions


def _result(**overrides: Any) -> ResultMessage:
    fields: dict[str, Any] = {
        "subtype": "success", "duration_ms": 10, "duration_api_ms": 5, "total_cost_usd": 0.25,
        "num_turns": 3, "is_error": False, "result": "ok", "session_id": "s1",
    }
    fields.update(overrides)
    return ResultMessage(**fields)


def _usage(*models: str, canonical: dict[str, str] | None = None) -> dict[str, Any]:
    usage: dict[str, Any] = {}
    for model in models:
        entry: dict[str, Any] = {"inputTokens": 1, "outputTokens": 1, "costUSD": 0.1}
        if canonical and model in canonical:
            entry["canonicalModel"] = canonical[model]
        usage[model] = entry
    return usage


class _Session:
    """Each call to ``_query`` plays the next script: messages, then maybe an error."""

    def __init__(self, *scripts: list[Any]) -> None:
        self.scripts = list(scripts)
        self.options: list[ClaudeAgentOptions] = []

    def __call__(self, **kwargs: Any) -> Any:
        self.options.append(kwargs["options"])
        script = self.scripts.pop(0) if len(self.scripts) > 1 else self.scripts[0]

        async def gen() -> Any:
            for item in script:
                if isinstance(item, BaseException):
                    raise item
                yield item

        return gen()

    @property
    def calls(self) -> int:
        return len(self.options)


async def _run(session: _Session, options: QueryOptions) -> Any:
    with patch("answerable.sdk._query", side_effect=session), \
         patch("asyncio.sleep", new_callable=AsyncMock):
        return await query(prompt="p", options=options)


def _cap_error(subtype: str, cost: float = 0.25) -> list[Any]:
    data = {"subtype": subtype, "is_error": True}
    return [
        _result(subtype=subtype, is_error=True, total_cost_usd=cost, result=None),
        ResultError("Command failed with exit code 1", data, exit_code=1),
    ]


class TestCapsAreNotRetried:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(("subtype", "kind"), [("error_max_turns", "turns"), ("error_max_budget_usd", "budget")])
    async def test_result_error_with_a_cap_subtype(self, subtype: str, kind: str) -> None:
        stats = RunStats()
        session = _Session(_cap_error(subtype, cost=0.4))
        with pytest.raises(SessionCapError) as exc:
            await _run(session, QueryOptions(stats=stats))
        assert exc.value.kind == kind
        assert "after 3 turn(s)" in str(exc.value)
        assert session.calls == 1
        assert stats.sessions == 1
        assert stats.cost_usd == pytest.approx(0.4)  # the stopped session still cost money
        assert stats.caps == {kind: 1}

    @pytest.mark.asyncio
    async def test_plain_process_error_after_a_cap_result(self) -> None:
        # Older SDKs raise a bare exit-code error, which is otherwise retried.
        stats = RunStats()
        session = _Session([
            _result(subtype="error_max_turns", is_error=True, result=None),
            RuntimeError("Command failed with exit code 1"),
        ])
        with pytest.raises(SessionCapError) as exc:
            await _run(session, QueryOptions(stats=stats))
        assert exc.value.kind == "turns"
        assert session.calls == 1

    @pytest.mark.asyncio
    async def test_cap_result_without_an_exception(self) -> None:
        stats = RunStats()
        session = _Session([_result(subtype="error_max_budget_usd", is_error=True, result="partial")])
        with pytest.raises(SessionCapError) as exc:
            await _run(session, QueryOptions(stats=stats))
        assert exc.value.kind == "budget"
        assert stats.cost_usd == pytest.approx(0.25)
        assert stats.caps == {"budget": 1}

    @pytest.mark.asyncio
    async def test_cap_subtype_on_a_successful_result_is_not_a_cap(self) -> None:
        # Only an error result reports a cap; is_error=False means the answer stands.
        session = _Session([_result(subtype="error_max_turns", is_error=False, result="fine")])
        assert (await _run(session, QueryOptions())).response == "fine"

    @pytest.mark.asyncio
    async def test_other_result_errors_are_still_retried(self) -> None:
        stats = RunStats()
        session = _Session(
            _cap_error("error_during_execution", cost=0.1),
            [_result(result="second")],
        )
        result = await _run(session, QueryOptions(stats=stats))
        assert result.response == "second"
        assert session.calls == 2
        assert stats.caps == {}
        assert stats.cost_usd == pytest.approx(0.35)


class _Hanging:
    """An SDK message stream that never yields; records aclose()."""

    def __init__(self) -> None:
        self.closed = False

    def __aiter__(self) -> _Hanging:
        return self

    async def __anext__(self) -> Any:
        await asyncio.Event().wait()

    async def aclose(self) -> None:
        self.closed = True


class TestTimeout:
    @pytest.mark.asyncio
    async def test_session_past_the_timeout_stops(self) -> None:
        stats = RunStats()
        streams: list[_Hanging] = []

        def start(**kwargs: Any) -> _Hanging:
            streams.append(_Hanging())
            return streams[-1]

        with patch("answerable.sdk._query", side_effect=start), pytest.raises(SessionCapError) as exc:
            await query(prompt="p", options=QueryOptions(stats=stats, timeout_seconds=0.01))
        assert exc.value.kind == "timeout"
        assert exc.value.setting == "session-timeout-minutes"
        assert len(streams) == 1  # not retried
        assert streams[0].closed  # the CLI is stopped now
        assert stats.caps == {"timeout": 1}

    @pytest.mark.asyncio
    async def test_a_timeout_error_from_the_sdk_is_not_a_cap(self) -> None:
        session = _Session([TimeoutError("socket timed out")])
        with pytest.raises(TimeoutError) as exc:
            await _run(session, QueryOptions(timeout_seconds=600))
        assert not isinstance(exc.value, SessionCapError)

    @pytest.mark.asyncio
    async def test_a_quick_session_is_unaffected(self) -> None:
        session = _Session([_result(result="fast")])
        assert (await _run(session, QueryOptions(timeout_seconds=600))).response == "fast"


class TestBudget:
    @pytest.mark.asyncio
    async def test_each_attempt_is_held_to_its_share(self) -> None:
        stats = RunStats()
        budget = RunBudget(1.0, lambda: stats.cost_usd)
        session = _Session(
            [_result(subtype="error_during_execution", is_error=True, total_cost_usd=0.5, result=None),
             RuntimeError("Command failed with exit code 1")],
            [_result(total_cost_usd=0.1)],
        )
        await _run(session, QueryOptions(stats=stats, budget=budget))
        assert [o.max_budget_usd for o in session.options] == [0.9, 0.45]
        assert stats.cost_usd == pytest.approx(0.6)
        assert budget.reserve() == pytest.approx(0.36)  # every reservation was released

    @pytest.mark.asyncio
    async def test_share_divides_the_budget(self) -> None:
        session = _Session([_result()])
        await _run(session, QueryOptions(budget=RunBudget(3.0, lambda: 0.0), budget_share=3))
        assert session.options[0].max_budget_usd == 0.9

    @pytest.mark.asyncio
    async def test_the_smaller_of_two_caps_wins(self) -> None:
        session = _Session([_result()])
        await _run(session, QueryOptions(max_budget_usd=0.2, budget=RunBudget(5.0, lambda: 0.0)))
        assert session.options[0].max_budget_usd == 0.2

    @pytest.mark.asyncio
    async def test_no_budget_sets_no_cap(self) -> None:
        session = _Session([_result()])
        await _run(session, QueryOptions(budget=RunBudget(0, lambda: 0.0)))
        assert session.options[0].max_budget_usd is None

    @pytest.mark.asyncio
    async def test_too_little_left_starts_no_session(self) -> None:
        stats = RunStats(cost_usd=0.99)
        session = _Session([_result()])
        with pytest.raises(SessionCapError) as exc:
            await _run(session, QueryOptions(stats=stats, budget=RunBudget(1.0, lambda: stats.cost_usd)))
        assert exc.value.kind == "budget"
        assert session.calls == 0
        assert stats.sessions == 0
        assert stats.caps == {"budget": 1}

    @pytest.mark.asyncio
    async def test_a_first_attempt_stopped_at_a_cap_is_not_a_retry(self) -> None:
        with pytest.raises(SessionCapError) as exc:
            await _run(_Session(_cap_error("error_max_budget_usd")), QueryOptions(budget=RunBudget(1.0, lambda: 0.0)))
        assert exc.value.retry is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("subtype", ["error_max_budget_usd", "error_max_turns"])
    async def test_a_retry_stopped_at_a_cap_says_so(self, subtype: str) -> None:
        # A retry reserves from what is left once other sessions have spent.
        session = _Session(
            [RuntimeError("Command failed with exit code 1")],
            [_result(subtype=subtype, is_error=True, result=None)],
        )
        with pytest.raises(SessionCapError) as exc:
            await _run(session, QueryOptions(budget=RunBudget(1.0, lambda: 0.0)))
        assert session.calls == 2
        assert exc.value.retry is True

    @pytest.mark.asyncio
    async def test_a_retry_the_budget_has_no_room_for_says_so(self) -> None:
        stats = RunStats()
        budget = RunBudget(1.0, lambda: stats.cost_usd)
        session = _Session(
            [_result(subtype="error_during_execution", is_error=True, total_cost_usd=0.97, result=None),
             RuntimeError("Command failed with exit code 1")],
        )
        with pytest.raises(SessionCapError) as exc:
            await _run(session, QueryOptions(stats=stats, budget=budget))
        assert session.calls == 1
        assert (exc.value.kind, exc.value.retry) == ("budget", True)

    @pytest.mark.asyncio
    async def test_a_capped_session_releases_its_reservation(self) -> None:
        stats = RunStats()
        budget = RunBudget(1.0, lambda: stats.cost_usd)
        with pytest.raises(SessionCapError):
            await _run(_Session(_cap_error("error_max_budget_usd", cost=0.5)), QueryOptions(stats=stats, budget=budget))
        assert budget.reserve() == pytest.approx(0.45)


def _said(text: str = "working") -> AssistantMessage:
    return AssistantMessage(content=[TextBlock(text=text)], model="main-model")


class TestCostWithoutAReport:
    """A session that started but stopped before Claude Code reported its
    cost counts at all it was allowed to spend, so the budget stays honest."""

    @pytest.mark.asyncio
    async def test_a_timeout_after_spending_counts_the_whole_share(self) -> None:
        stats = RunStats()
        budget = RunBudget(2.0, lambda: stats.cost_usd)

        def start(**kwargs: Any) -> Any:
            async def gen() -> Any:
                yield _said()
                await asyncio.Event().wait()

            return gen()

        with patch("answerable.sdk._query", side_effect=start), pytest.raises(SessionCapError) as exc:
            await query(prompt="p", options=QueryOptions(stats=stats, budget=budget, timeout_seconds=0.05))
        assert exc.value.kind == "timeout"
        assert stats.cost_usd == pytest.approx(1.8)
        assert stats.unreported_cost_sessions == 1
        assert budget.reserve() == pytest.approx(0.9 * (2.0 - 1.8))

    @pytest.mark.asyncio
    async def test_a_crash_after_spending_counts_and_the_retry_gets_what_is_left(self) -> None:
        stats = RunStats()
        budget = RunBudget(1.0, lambda: stats.cost_usd)
        session = _Session(
            [SystemMessage(subtype="init", data={}), _said(), RuntimeError("Command failed with exit code 1")],
            [_result(total_cost_usd=0.04)],
        )
        result = await _run(session, QueryOptions(stats=stats, budget=budget))
        assert result.response == "ok"
        assert [o.max_budget_usd for o in session.options] == [0.9, 0.09]
        assert stats.cost_usd == pytest.approx(0.94)
        assert stats.unreported_cost_sessions == 1

    @pytest.mark.asyncio
    async def test_a_disallowed_tool_counts_its_max_budget(self) -> None:
        stats = RunStats()
        message = AssistantMessage(content=[ToolUseBlock(id="1", name="Bash", input={})], model="main-model")
        with pytest.raises(DisallowedToolError):
            await _run(_Session([message, _result()]), QueryOptions(stats=stats, max_budget_usd=0.3))
        assert stats.cost_usd == pytest.approx(0.3)
        assert stats.unreported_cost_sessions == 1

    @pytest.mark.asyncio
    async def test_without_a_cap_the_cost_is_unknown(self, caplog: pytest.LogCaptureFixture) -> None:
        stats = RunStats()
        with caplog.at_level(logging.WARNING, logger="answerable"), pytest.raises(ValueError):
            await _run(_Session([_said(), ValueError("boom")]), QueryOptions(stats=stats))
        assert stats.cost_usd is None
        assert stats.unreported_cost_sessions == 1
        assert "before it reported its cost" in caplog.text

    @pytest.mark.asyncio
    async def test_a_session_that_never_started_costs_nothing(self) -> None:
        # A stalled handshake: the CLI sent nothing, so it called no model.
        stats = RunStats()
        budget = RunBudget(1.0, lambda: stats.cost_usd)
        session = _Session([Exception("Control request timeout: initialize")], [_result(total_cost_usd=0.1)])
        await _run(session, QueryOptions(stats=stats, budget=budget))
        assert [o.max_budget_usd for o in session.options] == [0.9, 0.9]
        assert stats.cost_usd == pytest.approx(0.1)
        assert stats.unreported_cost_sessions == 0

    @pytest.mark.asyncio
    async def test_a_reported_cost_is_not_replaced(self) -> None:
        stats = RunStats()
        with pytest.raises(SessionCapError):
            await _run(_Session([_said(), *_cap_error("error_max_turns", cost=0.2)]),
                       QueryOptions(stats=stats, max_budget_usd=0.5))
        assert stats.cost_usd == pytest.approx(0.2)
        assert stats.unreported_cost_sessions == 0


class TestModelControls:
    @pytest.mark.asyncio
    async def test_fallback_model_reaches_the_sdk(self) -> None:
        session = _Session([_result()])
        await _run(session, QueryOptions(model="main-model", fallback_model="spare-model"))
        assert (session.options[0].model, session.options[0].fallback_model) == ("main-model", "spare-model")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("fallback", [None, "", "main-model"])
    async def test_no_fallback_or_the_same_model_is_left_out(self, fallback: str | None) -> None:
        session = _Session([_result()])
        await _run(session, QueryOptions(model="main-model", fallback_model=fallback))
        assert session.options[0].fallback_model is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("turns", "expected"), [(None, None), (0, None), (5, 5)])
    async def test_max_turns_zero_is_no_limit(self, turns: int | None, expected: int | None) -> None:
        session = _Session([_result()])
        await _run(session, QueryOptions(max_turns=turns))
        assert session.options[0].max_turns == expected

    @pytest.mark.asyncio
    async def test_env_reaches_the_cli(self) -> None:
        session = _Session([_result()])
        env = {"CLAUDE_CODE_USE_BEDROCK": "1", "CLAUDE_CODE_USE_VERTEX": ""}
        await _run(session, QueryOptions(env=env))
        assert session.options[0].env == env
        assert session.options[0].env is not env

    @pytest.mark.asyncio
    @pytest.mark.parametrize("env", [None, {}])
    async def test_no_env_inherits(self, env: dict[str, str] | None) -> None:
        session = _Session([_result()])
        await _run(session, QueryOptions(env=env))
        assert session.options[0].env == {}

    @pytest.mark.asyncio
    async def test_limits_hold_with_every_option_set(self) -> None:
        session = _Session([_result()])
        await _run(session, QueryOptions(
            model="main-model", fallback_model="spare-model", effort="max", max_turns=9,
            timeout_seconds=60, budget=RunBudget(2.0, lambda: 0.0), env={"CLAUDE_CODE_USE_VERTEX": "1"},
        ))
        sdk_options = session.options[0]
        assert sdk_options.tools == ["Read", "Glob", "Grep"]
        assert sdk_options.allowed_tools == []
        assert sdk_options.permission_mode == "dontAsk"
        assert sdk_options.setting_sources == []
        assert sdk_options.strict_mcp_config is True
        assert sdk_options.mcp_servers == {}
        assert sdk_options.skills == []
        assert sdk_options.verbatim_prompts is True
        assert sdk_options.hooks is None


class TestModelsServed:
    @pytest.mark.asyncio
    async def test_configured_model_served(self) -> None:
        stats = RunStats()
        session = _Session([_result(model_usage=_usage("main-model"))])
        result = await _run(session, QueryOptions(model="main-model", stats=stats))
        assert result.models == ["main-model"]
        assert stats.models == {"main-model": 1}
        assert stats.fallback_sessions == 0

    @pytest.mark.asyncio
    async def test_another_model_is_flagged(self, caplog: pytest.LogCaptureFixture) -> None:
        stats = RunStats()
        session = _Session([_result(model_usage=_usage("spare-model"))])
        with caplog.at_level(logging.WARNING, logger="answerable"):
            await _run(session, QueryOptions(model="main-model", fallback_model="spare-model", stats=stats))
        assert stats.fallback_sessions == 1
        assert "not the configured model main-model" in caplog.text

    @pytest.mark.asyncio
    async def test_a_small_chore_model_beside_it_is_not_a_fallback(self) -> None:
        stats = RunStats()
        session = _Session([_result(model_usage=_usage("chore-model", "main-model"))])
        result = await _run(session, QueryOptions(model="main-model", stats=stats))
        assert result.models == ["chore-model", "main-model"]
        assert stats.fallback_sessions == 0

    @pytest.mark.asyncio
    async def test_provider_ids_match_by_canonical_model(self) -> None:
        stats = RunStats()
        usage = _usage("region.main-model-v1:0", canonical={"region.main-model-v1:0": "main-model"})
        await _run(_Session([_result(model_usage=usage)]), QueryOptions(model="main-model", stats=stats))
        assert stats.fallback_sessions == 0

    @pytest.mark.asyncio
    async def test_a_fallback_that_took_over_part_way_is_flagged(self, caplog: pytest.LogCaptureFixture) -> None:
        # The configured model served the first turns, then the fallback model the rest.
        stats = RunStats()
        session = _Session([_result(model_usage=_usage("main-model", "spare-model"))])
        with caplog.at_level(logging.WARNING, logger="answerable"):
            result = await _run(session, QueryOptions(model="main-model", fallback_model="spare-model", stats=stats))
        assert result.models == ["main-model", "spare-model"]
        assert stats.fallback_sessions == 1
        assert "in part by the fallback model spare-model" in caplog.text

    @pytest.mark.asyncio
    async def test_a_fallback_is_found_by_its_canonical_model(self) -> None:
        stats = RunStats()
        usage = _usage("main-model", "region.spare-model-v1:0", canonical={"region.spare-model-v1:0": "spare-model"})
        await _run(_Session([_result(model_usage=usage)]),
                   QueryOptions(model="main-model", fallback_model="spare-model", stats=stats))
        assert stats.fallback_sessions == 1

    @pytest.mark.asyncio
    async def test_a_chore_model_is_not_the_fallback(self) -> None:
        stats = RunStats()
        await _run(_Session([_result(model_usage=_usage("chore-model", "main-model"))]),
                   QueryOptions(model="main-model", fallback_model="spare-model", stats=stats))
        assert stats.fallback_sessions == 0

    @pytest.mark.asyncio
    async def test_a_fallback_that_is_the_model_without_its_suffix_is_not_flagged(self) -> None:
        stats = RunStats()
        await _run(_Session([_result(model_usage=_usage("main-model"))]),
                   QueryOptions(model="main-model[1m]", fallback_model="main-model", stats=stats))
        assert stats.fallback_sessions == 0

    @pytest.mark.asyncio
    async def test_a_context_suffix_is_not_another_model(self, caplog: pytest.LogCaptureFixture) -> None:
        # Claude Code drops "[1m]" from the ID it calls the API with and reports.
        stats = RunStats()
        usage = _usage("main-model", canonical={"main-model": "main-model"})
        with caplog.at_level(logging.WARNING, logger="answerable"):
            await _run(_Session([_result(model_usage=usage)]), QueryOptions(model="main-model[1m]", stats=stats))
        assert stats.models == {"main-model": 1}
        assert stats.fallback_sessions == 0
        assert "configured model" not in caplog.text

    @pytest.mark.asyncio
    async def test_a_suffixed_model_served_is_the_configured_one(self) -> None:
        stats = RunStats()
        await _run(_Session([_result(model_usage=_usage("main-model[1m]"))]), QueryOptions(model="main-model", stats=stats))
        assert stats.fallback_sessions == 0

    @pytest.mark.asyncio
    async def test_a_suffix_does_not_hide_another_model(self) -> None:
        stats = RunStats()
        await _run(_Session([_result(model_usage=_usage("spare-model"))]), QueryOptions(model="main-model[1m]", stats=stats))
        assert stats.fallback_sessions == 1

    @pytest.mark.asyncio
    async def test_unsafe_keys_are_left_out(self) -> None:
        stats = RunStats()
        usage = _usage("main-model", "bad model\n::error::x", "<script>", "x" * 300)
        result = await _run(_Session([_result(model_usage=usage)]), QueryOptions(stats=stats))
        assert result.models == ["main-model"]
        assert stats.models == {"main-model": 1}

    @pytest.mark.asyncio
    async def test_models_are_counted_for_a_capped_session(self) -> None:
        stats = RunStats()
        script = _cap_error("error_max_turns")
        script[0] = _result(subtype="error_max_turns", is_error=True, model_usage=_usage("main-model"))
        with pytest.raises(SessionCapError):
            await _run(_Session(script), QueryOptions(model="main-model", stats=stats))
        assert stats.models == {"main-model": 1}

    @pytest.mark.asyncio
    async def test_no_usage_reported_flags_nothing(self) -> None:
        stats = RunStats()
        await _run(_Session([_result(model_usage=None)]), QueryOptions(model="main-model", stats=stats))
        assert stats.models == {}
        assert stats.fallback_sessions == 0


def test_sdk_versions() -> None:
    versions = sdk_versions()
    assert versions["sdk"] == claude_agent_sdk.__version__
    assert versions.get("claude_code", "x")
