"""decide_exit: today's exit rules, in one pure function."""

from __future__ import annotations

import pytest

from answerable.gate import ExitDecision, ExitInputs, Result, decide_exit


@pytest.mark.parametrize(("inputs", "expected"), [
    (ExitInputs(mode="review"), (0, Result.PASSED)),
    (ExitInputs(mode="review", blocking_posted=1), (1, Result.FAILED_FINDINGS)),
    (ExitInputs(mode="dry-run", blocking_posted=2), (1, Result.FAILED_FINDINGS)),
    (ExitInputs(mode="replies", blocking_unanswered=1), (1, Result.FAILED_UNANSWERED)),
    (ExitInputs(mode="replies"), (0, Result.PASSED)),
    # Unanswered findings count only in replies mode, posted ones only outside it.
    (ExitInputs(mode="review", blocking_unanswered=3), (0, Result.PASSED)),
    (ExitInputs(mode="replies", blocking_posted=3), (0, Result.PASSED)),
    # Errors and unusable answers win over findings.
    (ExitInputs(mode="review", error="GitHubError"), (1, Result.FAILED_ERROR)),
    (ExitInputs(mode="replies", error="GitHubError"), (1, Result.FAILED_ERROR)),
    (ExitInputs(mode="review", unusable=True, blocking_posted=1), (1, Result.FAILED_ERROR)),
    (ExitInputs(mode="dry-run", unusable=True), (1, Result.FAILED_ERROR)),
])
def test_rules(inputs: ExitInputs, expected: tuple[int, Result]) -> None:
    decision = decide_exit(inputs)
    assert decision == expected
    assert isinstance(decision, ExitDecision)
    assert (decision.code == 0) is (decision.result is Result.PASSED)


def test_result_names_are_the_documented_words() -> None:
    assert [str(r) for r in Result] == [
        "passed", "failed-findings", "failed-unanswered", "failed-error", "failed-incomplete",
        "observe-would-fail", "error-allowed", "carried-forward", "skipped", "withheld",
    ]


@pytest.mark.parametrize(("inputs", "expected"), [
    (ExitInputs(mode="review", skipped=True), (0, Result.SKIPPED)),
    (ExitInputs(mode="dry-run", skipped=True), (0, Result.SKIPPED)),
    # A skip never hides an error; replies mode is never skipped.
    (ExitInputs(mode="review", skipped=True, error="GitHubError"), (1, Result.FAILED_ERROR)),
    (ExitInputs(mode="replies", skipped=True, blocking_unanswered=1), (1, Result.FAILED_UNANSWERED)),
    (ExitInputs(mode="replies", skipped=True), (0, Result.PASSED)),
])
def test_skipped(inputs: ExitInputs, expected: tuple[int, Result]) -> None:
    assert decide_exit(inputs) == expected
