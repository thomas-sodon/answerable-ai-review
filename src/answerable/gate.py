"""The exit code and result name of a run, decided in one place.

:func:`decide_exit` is pure: the CLI gathers what happened into
:class:`ExitInputs` for the review, dry-run and replies paths alike, and the
answer is both the process exit code and the detailed :class:`Result` that
the run record, the job summary and the action outputs report.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, NamedTuple

Mode = Literal["review", "dry-run", "replies"]


class Result(StrEnum):
    """What a run ended as.  ``outcome`` is ``passed`` exactly when the exit code is 0."""

    PASSED = "passed"
    FAILED_FINDINGS = "failed-findings"
    FAILED_UNANSWERED = "failed-unanswered"
    FAILED_ERROR = "failed-error"
    FAILED_INCOMPLETE = "failed-incomplete"
    OBSERVE_WOULD_FAIL = "observe-would-fail"
    ERROR_ALLOWED = "error-allowed"
    CARRIED_FORWARD = "carried-forward"
    SKIPPED = "skipped"
    WITHHELD = "withheld"


@dataclass(frozen=True)
class ExitInputs:
    """What happened in a run, as far as the exit code is concerned.

    ``error`` is the class name of an error that ended the run early (a
    failed ``gh`` read, a crashed session, a failed post).  ``unusable`` is
    an answer from Claude that was unusable twice in a pass after the
    review, which fails the run once the findings are posted.
    ``blocking_posted`` counts findings newly posted or reopened (in a dry
    run, the ones that would be); ``blocking_unanswered`` counts findings
    still lacking an answer in replies mode.  Today every such finding
    blocks, whatever its severity.  ``tampered`` is set in replies mode when
    ``tamper-check`` is ``fail`` and someone else changed the reviewer's own
    reviews or comments (or that could not be checked).  ``skipped`` is set
    when a skip rule (:mod:`answerable.skip`) held and no review ran; it is
    ignored in replies mode, which is never skipped.
    """

    mode: Mode
    error: str | None = None
    unusable: bool = False
    blocking_posted: int = 0
    blocking_unanswered: int = 0
    tampered: bool = False
    skipped: bool = False


class ExitDecision(NamedTuple):
    code: int
    result: Result


def decide_exit(inputs: ExitInputs) -> ExitDecision:
    """Return the exit code and result for *inputs*.

    In order: an error that ended the run, an unusable answer, or (replies
    mode) tampering that ``tamper-check: fail`` fails on, fails
    (``failed-error``); then a skipped review passes (``skipped``); then a
    blocking finding posted, reopened or (dry run) about to be
    (``failed-findings``); then, in replies mode, a blocking unanswered
    finding (``failed-unanswered``); otherwise the run passes.
    """
    if inputs.error is not None or inputs.unusable:
        return ExitDecision(1, Result.FAILED_ERROR)
    if inputs.mode == "replies" and inputs.tampered:
        return ExitDecision(1, Result.FAILED_ERROR)
    if inputs.skipped and inputs.mode != "replies":
        return ExitDecision(0, Result.SKIPPED)
    if inputs.mode in ("review", "dry-run") and inputs.blocking_posted > 0:
        return ExitDecision(1, Result.FAILED_FINDINGS)
    if inputs.mode == "replies" and inputs.blocking_unanswered > 0:
        return ExitDecision(1, Result.FAILED_UNANSWERED)
    return ExitDecision(0, Result.PASSED)
