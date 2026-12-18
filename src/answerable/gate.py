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

# "command" is a comment command (answerable.commands), "local" a review of a
# local diff (answerable.local).
Mode = Literal["review", "dry-run", "replies", "command", "local"]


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
    ``error_allowed`` says ``on-error: warn`` allows *error*
    (:mod:`answerable.onerror`); it is honoured in review mode only, never
    with an unusable answer or a blocking finding posted.
    ``blocking_posted`` counts blocking findings newly posted or reopened (in
    a dry run, the ones that would be); ``blocking_unanswered`` counts
    blocking findings still lacking an answer in replies mode, and
    ``withheld`` other open pull requests on the same head commit that have
    some (:mod:`answerable.policy` decides which findings block), and
    ``displaced`` other open pull requests on the same head commit whose
    origin differs from this one's: a fork's beside one from this
    repository, either way round (``PRReviewer._same_head_origins``).
    ``tampered`` is set in replies mode when ``tamper-check`` is ``fail``
    and someone else changed the reviewer's own reviews or comments (or that
    could not be checked).  ``skipped`` is set when a skip rule
    (:mod:`answerable.skip`) held and no review ran; it is ignored in
    replies mode, which is never skipped.  ``carried_forward`` is set in
    review mode when the verdict of the last review was carried forward
    (:mod:`answerable.carry`) and no session ran.  ``incomplete`` says the review
    did not read the whole diff, a pass stopped at a cap, or the fix check
    left a dispute out past the permission budget; it fails only with
    ``fail_on_incomplete``, except for that last (``unjudged``), which fails
    either way, and as ``failed-incomplete`` even beside posted findings:
    the dispute left out still answers its thread, and the budget never
    relaxes the gate (X5).  With ``observe`` neither findings
    nor an incomplete review fail the run, but ``displaced`` still does; with
    ``fail_on_new_findings`` off, posted findings do not.
    """

    mode: Mode
    error: str | None = None
    unusable: bool = False
    blocking_posted: int = 0
    blocking_unanswered: int = 0
    tampered: bool = False
    skipped: bool = False
    carried_forward: bool = False
    error_allowed: bool = False
    withheld: int = 0
    displaced: int = 0
    incomplete: bool = False
    unjudged: bool = False
    observe: bool = False
    fail_on_new_findings: bool = True
    fail_on_incomplete: bool = False


class ExitDecision(NamedTuple):
    code: int
    result: Result


def decide_exit(inputs: ExitInputs) -> ExitDecision:
    """Return the exit code and result for *inputs*.

    In order:

    1. An error that ended the run or an unusable answer fails
       (``failed-error``), unless ``on-error: warn`` allows the error: then,
       in review mode with no unusable answer and nothing blocking posted,
       the run passes (``error-allowed``).
    2. In replies mode, tampering that ``tamper-check: fail`` fails on
       fails (``failed-error``).
    3. A skipped review passes (``skipped``), and so does a review whose
       verdict was carried forward (``carried-forward``).
    4. Outside replies mode, a review whose fix check left a dispute out
       past the permission budget (``unjudged``) fails
       (``failed-incomplete``), whatever was posted: the dispute still
       answers its thread, so a recipe that passes the review on
       ``failed-findings``, leaving the findings to the replies check, must
       not pass it (X5).
    5. A blocking finding posted, reopened or (dry run) about to be fails
       (``failed-findings``) unless ``fail_on_new_findings`` is off; in
       replies mode a blocking unanswered finding fails
       (``failed-unanswered``), and then one on another open pull request
       at the same head commit, or another open pull request there whose
       origin differs from this one's (``withheld``).
    6. Outside replies mode, an incomplete review fails
       (``failed-incomplete``) only with ``fail_on_incomplete``.
    7. Otherwise the run passes.

    With ``observe``, what steps 4 to 6 would fail passes instead
    (``observe-would-fail``); errors still fail, and so, in replies mode,
    does a pull request whose origin differs at the same head commit
    (``withheld``).  A fork's skipped review would pass the review check of
    the one from this repository, whose review fails under ``observe`` only
    on an error, which is just what that would hide.
    """
    if inputs.error is not None or inputs.unusable:
        if (
            inputs.error_allowed and inputs.error is not None and not inputs.unusable
            and inputs.mode == "review" and inputs.blocking_posted == 0
        ):
            return ExitDecision(0, Result.ERROR_ALLOWED)
        return ExitDecision(1, Result.FAILED_ERROR)
    if inputs.mode == "replies" and inputs.tampered:
        return ExitDecision(1, Result.FAILED_ERROR)
    if inputs.skipped and inputs.mode != "replies":
        return ExitDecision(0, Result.SKIPPED)
    if inputs.carried_forward and inputs.mode == "review":
        return ExitDecision(0, Result.CARRIED_FORWARD)
    failure: Result | None = None
    if inputs.mode == "replies":
        if inputs.blocking_unanswered > 0:
            failure = Result.FAILED_UNANSWERED
        elif inputs.withheld > 0 or inputs.displaced > 0:
            failure = Result.WITHHELD
    elif inputs.unjudged:
        # Before findings: a recipe may pass the review on failed-findings,
        # leaving them to the replies check, which counts this dispute (X5).
        failure = Result.FAILED_INCOMPLETE
    elif inputs.blocking_posted > 0 and inputs.fail_on_new_findings:
        failure = Result.FAILED_FINDINGS
    elif inputs.incomplete and inputs.fail_on_incomplete:
        failure = Result.FAILED_INCOMPLETE
    if failure is None:
        return ExitDecision(0, Result.PASSED)
    if inputs.observe:
        if inputs.mode == "replies" and inputs.displaced > 0:
            return ExitDecision(1, Result.WITHHELD)
        return ExitDecision(0, Result.OBSERVE_WOULD_FAIL)
    return ExitDecision(1, failure)
