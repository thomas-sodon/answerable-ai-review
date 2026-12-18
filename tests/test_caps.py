"""Session caps: the error, the CLI's result subtypes, and the run's budget."""

from __future__ import annotations

import pytest

from answerable.caps import (
    BUDGET_FLOOR_USD,
    BUDGET_HEADROOM,
    CAP_SETTINGS,
    RunBudget,
    SessionCapError,
    cap_of_subtype,
)


class TestSessionCapError:
    @pytest.mark.parametrize(("kind", "setting"), sorted(CAP_SETTINGS.items()))
    def test_names_the_setting_to_raise(self, kind: str, setting: str) -> None:
        exc = SessionCapError(kind)  # type: ignore[arg-type]
        assert (exc.kind, exc.setting) == (kind, setting)
        assert str(exc) == f"session stopped at the {setting} cap"

    def test_detail_follows_the_setting(self) -> None:
        assert str(SessionCapError("turns", "30 turns")) == "session stopped at the max-turns cap: 30 turns"

    def test_not_a_retry_unless_told(self) -> None:
        assert SessionCapError("budget").retry is False
        assert SessionCapError("budget", "d", retry=True).retry is True

    def test_settings_are_action_input_names(self) -> None:
        assert CAP_SETTINGS == {
            "turns": "max-turns", "budget": "max-cost-usd", "timeout": "session-timeout-minutes",
        }


class TestCapOfSubtype:
    def test_cap_subtypes(self) -> None:
        assert cap_of_subtype("error_max_turns") == "turns"
        assert cap_of_subtype("error_max_budget_usd") == "budget"

    @pytest.mark.parametrize("subtype", ["success", "error_during_execution", "", None, 3, ["error_max_turns"]])
    def test_anything_else_is_not_a_cap(self, subtype: object) -> None:
        assert cap_of_subtype(subtype) is None


class _Spend:
    def __init__(self, value: float | None = 0.0) -> None:
        self.value = value

    def __call__(self) -> float | None:
        return self.value


class TestRunBudget:
    def test_no_limit_reserves_nothing(self) -> None:
        budget = RunBudget(0, _Spend(100.0))
        assert not budget.limited
        assert budget.reserve() is None
        assert budget.reserve(5) is None
        budget.release(None)

    def test_negative_limit_is_no_limit(self) -> None:
        assert not RunBudget(-1, _Spend()).limited

    def test_one_session_gets_the_headroom_share(self) -> None:
        budget = RunBudget(2.0, _Spend(0.0))
        assert budget.reserve() == pytest.approx(2.0 * BUDGET_HEADROOM)

    def test_sessions_starting_together_split_what_is_left(self) -> None:
        budget = RunBudget(4.0, _Spend(1.0))
        first, second = budget.reserve(2), budget.reserve(2)
        assert first == second == pytest.approx(3.0 * BUDGET_HEADROOM / 2)
        assert (first or 0) + (second or 0) <= 3.0

    def test_reservations_never_add_up_past_what_is_left(self) -> None:
        budget = RunBudget(1.0, _Spend(0.0))
        first = budget.reserve()
        second = budget.reserve()  # started while the first still runs
        assert first == pytest.approx(0.9)
        assert second == pytest.approx(0.1)
        with pytest.raises(SessionCapError):
            budget.reserve()

    def test_release_frees_the_reservation(self) -> None:
        spend = _Spend(0.0)
        budget = RunBudget(1.0, spend)
        amount = budget.reserve()
        spend.value = 0.2  # the session's cost is now counted
        budget.release(amount)
        assert budget.reserve() == pytest.approx(0.8 * BUDGET_HEADROOM)

    def test_release_never_goes_below_zero(self) -> None:
        budget = RunBudget(1.0, _Spend(0.0))
        budget.release(5.0)
        assert budget.reserve() == pytest.approx(0.9)

    def test_below_the_floor_no_session_starts(self) -> None:
        budget = RunBudget(1.0, _Spend(1.0 - BUDGET_FLOOR_USD))
        with pytest.raises(SessionCapError) as exc:
            budget.reserve()
        assert exc.value.kind == "budget"
        assert exc.value.setting == "max-cost-usd"
        assert "$0.05 of $1.00 left" in str(exc.value)

    def test_spent_past_the_limit_leaves_nothing(self) -> None:
        budget = RunBudget(1.0, _Spend(3.0))
        assert budget.remaining() == 0.0
        with pytest.raises(SessionCapError):
            budget.reserve()

    def test_many_sessions_can_push_a_share_below_the_floor(self) -> None:
        budget = RunBudget(0.5, _Spend(0.0))
        with pytest.raises(SessionCapError):
            budget.reserve(10)  # 0.045 each

    @pytest.mark.parametrize("value", [None, True, "1.5", float("nan")])
    def test_odd_spend_counts_as_nothing_or_fails_closed(self, value: object) -> None:
        budget = RunBudget(1.0, lambda: value)  # type: ignore[arg-type,return-value]
        if value is None or value is True or isinstance(value, str):
            assert budget.spent() == 0.0
        else:
            # NaN spend: remaining() is not a number; no session must start.
            with pytest.raises(SessionCapError):
                budget.reserve()
