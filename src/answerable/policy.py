"""The gate policy: which findings fail a run, and what an allowed error is.

Every value comes from trusted settings (:mod:`answerable.settings`):
``fail_on``, ``fail_on_new_findings``, ``observe``, ``on_error``,
``fail_on_incomplete``, ``resolvers``, ``pre_existing`` and
``trusted_bots``.  The defaults are the gate 0.3.0 released: every new or
unanswered finding fails, any error fails, and a thread resolved by someone
who can answer (:class:`~answerable.answers.CanAnswer`) is answered.

A severity the gate cannot read (an untrusted object, a marker that is
missing or edited) always blocks, whatever ``fail_on`` says.

The texts that tell people how to answer (the review footer's hint, the
replies check's help, the "Dispute not accepted" reply and its gate reason)
are built here too, so none offers a resolve that would not count: under
``resolvers = "has-reply"`` resolving a thread alone does not answer it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from answerable.answers import trusted_bot_names
from answerable.markers import _DISPUTE_REJECTED_MARKER
from answerable.settings import (
    ON_ERROR_POLICIES,
    PRE_EXISTING_POLICIES,
    RESOLVERS,
    SEVERITIES,
    Settings,
)

_RANK = {severity: rank for rank, severity in enumerate(SEVERITIES)}

_FOOTER_RULE = "\n\n---\n"
_FOOTER_HEAD = "\n\n*AI-generated review by Answerable — "

# How to answer an inline finding, in the footer of every review (0.3.0's
# text under the default settings).  The forms are the ones the reviewer's
# reply reader takes.
_INLINE_ANSWER_HINT = (
    "To answer an inline finding, someone with write access resolves its thread or "
    "replies on it with a line that starts with `fixed in <commit>`, "
    "`disputed: <reason>` or `tracked in #<issue>`."
)
# The footer every review body ends with under the default settings: 0.3.0's.
DEFAULT_FOOTER = _FOOTER_RULE + _INLINE_ANSWER_HINT + _FOOTER_HEAD + "new findings fail this check*"
_INLINE_ANSWER_HINT_HAS_REPLY = (
    "To answer an inline finding, someone with write access replies on its thread with a "
    "line that starts with `fixed in <commit>`, `disputed: <reason>` or "
    "`tracked in #<issue>`. Resolving the thread alone does not answer it."
)
# What the replies check says about an unanswered thread, after the reason.
# ASCII and one line: it is also a GitHub Actions annotation.
_INLINE_ANSWER_HELP = (
    "Someone with write access has to {resolve}post a new reply that starts with one of: "
    "fixed in <commit>, disputed: <reason>, tracked in #<issue>."
)
_RESOLVE_OFFER = "resolve the thread, or "
_RESOLVE_ALONE = "Resolving the thread alone does not answer it."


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
    resolvers: str = "can-answer"
    pre_existing: str = "block"
    trusted_bots: frozenset[str] = frozenset()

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

        return cls(
            fail_on=choice("fail_on", SEVERITIES, "nit"),
            fail_on_new_findings=flag("fail_on_new_findings", True),
            observe=flag("observe", False),
            on_error=choice("on_error", ON_ERROR_POLICIES, "fail"),
            fail_on_incomplete=flag("fail_on_incomplete", False),
            resolvers=choice("resolvers", RESOLVERS, "can-answer"),
            pre_existing=choice("pre_existing", PRE_EXISTING_POLICIES, "block"),
            trusted_bots=trusted_bot_names(settings.get_str("trusted_bots")),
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
        """The footer that ends every review body, with how to answer an inline
        finding (:meth:`inline_answer_hint`) and what fails the check;
        :data:`DEFAULT_FOOTER` by default."""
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
        return _FOOTER_RULE + self.inline_answer_hint() + _FOOTER_HEAD + tail + "*"

    @property
    def resolve_answers(self) -> bool:
        """Whether resolving a thread alone can answer it (``resolvers`` is not ``has-reply``)."""
        return self.resolvers != "has-reply"

    def inline_answer_hint(self) -> str:
        """How to answer an inline finding, for the review footer."""
        return _INLINE_ANSWER_HINT if self.resolve_answers else _INLINE_ANSWER_HINT_HAS_REPLY

    def resolve_offer(self, *, resolved: bool) -> str:
        """The ``{resolve}`` slot of the replies check's help: an offer to
        resolve the thread, when it is open and resolving would answer it."""
        return _RESOLVE_OFFER if self.resolve_answers and not resolved else ""

    def inline_answer_help(self, *, resolved: bool) -> str:
        """What the replies check says, after the reason, about an unanswered thread."""
        help_text = _INLINE_ANSWER_HELP.format(resolve=self.resolve_offer(resolved=resolved))
        return help_text if self.resolve_answers else f"{help_text} {_RESOLVE_ALONE}"

    def rejected_reply(self, reason: str) -> str:
        """The reviewer's "Dispute not accepted" reply, with the reviewer's *reason*."""
        if self.resolve_answers:
            tail = (
                "If that is wrong, resolve the thread to overrule it, or start a new reply with "
                "`disputed:` and say what it misses."
            )
        else:
            tail = f"If that is wrong, start a new reply with `disputed:` and say what it misses. {_RESOLVE_ALONE}"
        return f"{_DISPUTE_REJECTED_MARKER}, so this thread needs another answer.\n\n{reason}\n\n{tail}"

    def rejected_reason(self) -> str:
        """Why the replies check counts a thread whose dispute was not accepted as unanswered."""
        if self.resolve_answers:
            return (
                "The reviewer checked the dispute and the code contradicts it; its reply says "
                "how. Resolve the thread to overrule it, or answer again."
            )
        return (
            "The reviewer checked the dispute and the code contradicts it; its reply says "
            f"how. Answer again. {_RESOLVE_ALONE}"
        )
