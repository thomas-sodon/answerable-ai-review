"""The session plan: which model, effort, caps and env each pass's sessions get."""

from __future__ import annotations

import pytest

from answerable.caps import RunBudget
from answerable.sdk import REVIEW_MODEL, RunStats
from answerable.sessions import SessionPlan, SetupError, plan_sessions, setting_problems, setup_problems
from answerable.settings import Settings

PASSES = ("review", "verify", "dedupe", "fix-check")


class TestPlan:
    def test_defaults_are_todays_sessions(self) -> None:
        plan = plan_sessions(Settings())
        assert plan == SessionPlan()
        assert (plan.model, plan.effort, plan.fallback_model, plan.light_model) == (REVIEW_MODEL, "high", None, None)
        assert (plan.max_turns, plan.timeout_seconds, dict(plan.env)) == (None, None, {})

    def test_settings_reach_the_plan(self) -> None:
        plan = plan_sessions(Settings({
            "model": "main-model", "fallback_model": "spare-model", "light_model": "light-model",
            "effort": "low", "max_turns": 12, "session_timeout_minutes": 3,
        }))
        assert plan.model == "main-model"
        assert plan.fallback_model == "spare-model"
        assert plan.light_model == "light-model"
        assert plan.effort == "low"
        assert plan.max_turns == 12
        assert plan.timeout_seconds == 180.0

    @pytest.mark.parametrize("name", ["max_turns", "session_timeout_minutes"])
    def test_zero_is_no_cap(self, name: str) -> None:
        plan = plan_sessions(Settings({name: 0}))
        assert plan.max_turns is None and plan.timeout_seconds is None

    def test_provider_env(self) -> None:
        plan = plan_sessions(Settings({"provider": "vertex", "model": "main-model"}))
        assert dict(plan.env) == {
            "CLAUDE_CODE_USE_BEDROCK": "", "CLAUDE_CODE_USE_VERTEX": "1", "CLAUDE_CODE_USE_FOUNDRY": "",
        }

    @pytest.mark.parametrize("provider", ["bedrock", "vertex", "foundry"])
    def test_another_provider_needs_a_model(self, provider: str) -> None:
        with pytest.raises(SetupError, match=f"provider {provider} needs the model setting"):
            plan_sessions(Settings({"provider": provider}))

    def test_fallback_equal_to_the_model_is_refused(self) -> None:
        with pytest.raises(SetupError, match="fallback-model must differ from model"):
            plan_sessions(Settings({"model": "main-model", "fallback_model": "main-model"}))

    def test_fallback_equal_to_the_built_in_model_is_refused(self) -> None:
        with pytest.raises(SetupError, match="fallback-model must differ"):
            plan_sessions(Settings({"fallback_model": REVIEW_MODEL}))

    def test_fallback_equal_to_the_light_model_is_allowed(self) -> None:
        plan = plan_sessions(Settings({"light_model": "light-model", "fallback_model": "light-model"}))
        options = plan.options("dedupe", stats=RunStats())
        assert (options.model, options.fallback_model) == ("light-model", None)


class TestOptions:
    PLAN = SessionPlan(
        model="main-model", fallback_model="spare-model", light_model="light-model", effort="max",
        max_turns=7, timeout_seconds=60.0, env={"CLAUDE_CODE_USE_FOUNDRY": "1"},
    )

    def test_light_model_serves_dedupe_only(self) -> None:
        models = {kind: self.PLAN.options(kind, stats=RunStats()).model for kind in PASSES}  # type: ignore[arg-type]
        assert models == {"review": "main-model", "verify": "main-model", "dedupe": "light-model",
                          "fix-check": "main-model"}

    def test_without_a_light_model_dedupe_uses_the_main_model(self) -> None:
        assert SessionPlan(model="main-model").options("dedupe", stats=RunStats()).model == "main-model"

    @pytest.mark.parametrize("kind", PASSES)
    def test_every_pass_shares_the_rest(self, kind: str) -> None:
        stats = RunStats()
        options = self.PLAN.options(kind, stats=stats, share=3)  # type: ignore[arg-type]
        assert options.fallback_model == "spare-model"
        assert (options.effort, options.max_turns, options.timeout_seconds) == ("max", 7, 60.0)
        assert options.env == {"CLAUDE_CODE_USE_FOUNDRY": "1"}
        assert options.stats is stats
        assert options.budget_share == 3

    def test_env_is_a_copy(self) -> None:
        options = self.PLAN.options("review", stats=RunStats())
        assert options.env is not None
        options.env["X"] = "1"
        assert "X" not in self.PLAN.env

    def test_no_env_is_none(self) -> None:
        assert SessionPlan().options("review", stats=RunStats()).env is None

    def test_budget_only_with_a_limit(self) -> None:
        limited = RunBudget(1.0, lambda: 0.0)
        assert SessionPlan().options("review", stats=RunStats(), budget=limited).budget is limited
        assert SessionPlan().options("review", stats=RunStats(), budget=RunBudget(0, lambda: 0.0)).budget is None

    @pytest.mark.parametrize("share", [0, -2])
    def test_share_is_at_least_one(self, share: int) -> None:
        assert SessionPlan().options("review", stats=RunStats(), share=share).budget_share == 1


class TestSetupProblems:
    def test_none_by_default(self) -> None:
        assert setup_problems(Settings(), {}) == []

    def test_settings_and_environment_together(self) -> None:
        problems = setup_problems(Settings({"provider": "vertex", "fallback_model": REVIEW_MODEL}), {})
        assert problems == [
            "provider vertex needs the model setting (input model, --model): a model ID that vertex accepts",
            "provider vertex needs CLOUD_ML_REGION in the environment",
            "provider vertex needs ANTHROPIC_VERTEX_PROJECT_ID in the environment",
        ]

    def test_setting_problems(self) -> None:
        assert setting_problems(Settings({"model": "a", "fallback_model": "a"})) == [
            "fallback-model must differ from model",
        ]
        assert setting_problems(Settings({"model": "a", "fallback_model": "b"})) == []
