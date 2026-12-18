"""Caps on Claude sessions: turns, time, and the run's cost budget.

A session stopped by a cap raises :class:`SessionCapError`.  It is never
retried: the same prompt would hit the same cap, and a pull request's text
can try to make a session long or costly.  What a cap means for the run is
decided by the pass it hit (``review.py``): the review itself, or a part of
a split review, fails the run; verification, dedupe and the fix check keep
what they had and mark the review incomplete.

:class:`RunBudget` splits the run's ``max_cost_usd`` across sessions.  Each
session is given at most 90% of what is left, divided by the number of
sessions starting together, and no session starts with less than
:data:`BUDGET_FLOOR_USD`.  Claude Code checks the cap against its own
estimate, which can pass it, hence the headroom.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from typing import Final, Literal

CapKind = Literal["turns", "budget", "timeout"]

# The setting behind each cap, as the action input names it.
CAP_SETTINGS: Final[dict[str, str]] = {
    "turns": "max-turns",
    "budget": "max-cost-usd",
    "timeout": "session-timeout-minutes",
}

# Result subtypes the CLI reports for a session it stopped at a cap.
CAP_SUBTYPES: Final[dict[str, CapKind]] = {
    "error_max_turns": "turns",
    "error_max_budget_usd": "budget",
}

# Share of the remaining budget handed out, leaving room for the CLI's estimate.
BUDGET_HEADROOM: Final = 0.9
# No session starts with less than this (US dollars).
BUDGET_FLOOR_USD: Final = 0.05


class SessionCapError(RuntimeError):
    """A session stopped at, or could not start under, one of the caps.

    *retry* says the session was a retry (by the SDK, or of an unusable
    answer): it reserved its share of :class:`RunBudget` after other
    sessions' costs may have been counted, where a first attempt of
    sessions starting together reserves before any is.
    """

    def __init__(self, kind: CapKind, detail: str = "", *, retry: bool = False) -> None:
        self.kind: CapKind = kind
        self.setting = CAP_SETTINGS[kind]
        self.retry = retry
        message = f"session stopped at the {self.setting} cap"
        super().__init__(f"{message}: {detail}" if detail else message)


def cap_of_subtype(subtype: object) -> CapKind | None:
    """The cap a CLI result *subtype* reports, or ``None``."""
    return CAP_SUBTYPES.get(subtype) if isinstance(subtype, str) else None


class RunBudget:
    """The run's cost cap, shared by every session.

    *spent* returns the cost so far (``None`` = nothing reported), counting
    every session, retried and failed ones included.  A limit of 0 means no
    cap.  Sessions call :meth:`reserve` before they start and
    :meth:`release` once their cost has been added to *spent*.
    """

    def __init__(self, limit_usd: float, spent: Callable[[], float | None]) -> None:
        self.limit = max(float(limit_usd), 0.0)
        self._spent = spent
        self._reserved = 0.0

    @property
    def limited(self) -> bool:
        return self.limit > 0

    def spent(self) -> float:
        value = self._spent()
        if not isinstance(value, int | float) or isinstance(value, bool):
            return 0.0
        # A cost that is not a number fails closed: nothing is left.
        return float(value) if math.isfinite(value) else math.inf

    def remaining(self) -> float:
        return max(self.limit - self.spent(), 0.0)

    def reserve(self, share: int = 1) -> float | None:
        """The budget for one session of *share* starting together.

        ``None`` without a cap.  Raises :class:`SessionCapError` when less
        than :data:`BUDGET_FLOOR_USD` would be left for it.
        """
        if not self.limited:
            return None
        remaining = self.remaining()
        fair = remaining * BUDGET_HEADROOM / max(share, 1)
        amount = min(fair, remaining - self._reserved)
        if not amount >= BUDGET_FLOOR_USD:
            raise SessionCapError(
                "budget", f"${remaining:.2f} of ${self.limit:.2f} left, too little for another session",
            )
        self._reserved += amount
        return amount

    def release(self, amount: float | None) -> None:
        """Give back a reservation once the session's cost is counted."""
        if amount:
            self._reserved = max(self._reserved - amount, 0.0)
