"""The gate policy: which findings fail a run, and what an allowed error is.

Every value comes from trusted settings (:mod:`answerable.settings`):
``fail_on``, ``fail_on_new_findings``, ``observe``, ``on_error``,
``fail_on_incomplete``, ``resolvers``, ``answer_authors``, ``pre_existing``
and ``bot_login``.  The defaults are the gate as it always was: every new
or unanswered finding fails, any error fails, and a resolved thread is
answered.

A severity the gate cannot read (an untrusted object, a marker that is
missing or edited) always blocks, whatever ``fail_on`` says.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from answerable.identity import Actor
from answerable.settings import (
    ANSWER_AUTHORS,
    ON_ERROR_POLICIES,
    PRE_EXISTING_POLICIES,
    RESOLVERS,
    SEVERITIES,
    Settings,
    login_actor,
)

_RANK = {severity: rank for rank, severity in enumerate(SEVERITIES)}

_FOOTER_HEAD = "\n\n---\n*AI-generated review by Answerable — "
# The footer every review body ends with under the default settings.
DEFAULT_FOOTER = _FOOTER_HEAD + "new findings fail this check*"


def known_severity(severity: object) -> str | None:
    """*severity* when it is one of :data:`~answerable.settings.SEVERITIES`, else ``None``."""
    return severity if isinstance(severity, str) and severity in _RANK else None


def stricter_severity(*severities: object) -> str | None:
    """The highest of *severities*; ``None`` (blocks always) when any is unknown.

    Empty strings are skipped: they mean "not recorded".
    """
    best: str | None = None
    for severity in severities:
        if severity == "":
            continue
        known = known_severity(severity)
        if known is None:
            return None
        if best is None or _RANK[known] > _RANK[best]:
            best = known
    return best


def gate_severity(finding: object) -> str | None:
    """The severity the gate judges *finding* by: the higher of its severity
    and the one the review first reported (``reported_severity``), so a
    verifier's revision never lowers it."""
    return stricter_severity(
        getattr(finding, "severity", None), getattr(finding, "reported_severity", ""),
    )


@dataclass(frozen=True)
class GatePolicy:
    """The trusted settings that decide what fails a run (module docstring)."""

    fail_on: str = "nit"
    fail_on_new_findings: bool = True
    observe: bool = False
    on_error: str = "fail"
    fail_on_incomplete: bool = False
    resolvers: str = "any"
    answer_authors: str = "any"
    pre_existing: str = "block"
    bot_login: Actor | None = None

    @classmethod
    def from_settings(cls, settings: object) -> GatePolicy:
        """The policy *settings* give; anything but :class:`Settings` is the default."""
        if not isinstance(settings, Settings):
            return cls()

        def choice(name: str, choices: tuple[str, ...], default: str) -> str:
            value = settings.get_str(name)
            return value if value in choices else default

        def flag(name: str, default: bool) -> bool:
            value = settings.get(name)
            return value if isinstance(value, bool) else default

        bot = settings.get_str("bot_login")
        return cls(
            fail_on=choice("fail_on", SEVERITIES, "nit"),
            fail_on_new_findings=flag("fail_on_new_findings", True),
            observe=flag("observe", False),
            on_error=choice("on_error", ON_ERROR_POLICIES, "fail"),
            fail_on_incomplete=flag("fail_on_incomplete", False),
            resolvers=choice("resolvers", RESOLVERS, "any"),
            answer_authors=choice("answer_authors", ANSWER_AUTHORS, "any"),
            pre_existing=choice("pre_existing", PRE_EXISTING_POLICIES, "block"),
            bot_login=login_actor(bot) if bot else None,
        )

    def blocks(self, severity: object, *, pre_existing: object = False) -> bool:
        """Whether a finding of *severity* fails the check.

        An unknown *severity* always does.  A finding whose trusted facts say
        it is *pre_existing* does not under ``pre_existing = "non-blocking"``.
        """
        if pre_existing is True and self.pre_existing == "non-blocking":
            return False
        known = known_severity(severity)
        if known is None:
            return True
        return _RANK[known] >= _RANK[self.fail_on]

    def blocks_finding(self, finding: Any) -> bool:
        """:meth:`blocks` for a review finding, by its :func:`gate_severity`.

        Its ``pre_existing`` is the review's own, which
        :class:`~answerable.noise.DiffFacts` confirmed.
        """
        return self.blocks(
            gate_severity(finding), pre_existing=getattr(finding, "pre_existing", False),
        )

    def footer(self) -> str:
        """The footer that ends every review body; :data:`DEFAULT_FOOTER` by default."""
        if self.observe:
            tail = "observe mode: findings do not fail this check"
        elif not self.fail_on_new_findings:
            tail = "new findings do not fail this check"
        elif self.fail_on == "bug":
            tail = "new bugs fail this check"
        elif self.fail_on == "suggestion":
            tail = "new bugs and suggestions fail this check"
        else:
            tail = "new findings fail this check"
        return _FOOTER_HEAD + tail + "*"
