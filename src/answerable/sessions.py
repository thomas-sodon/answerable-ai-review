"""How each Claude session of a review is set up: model, effort, caps, provider.

:func:`plan_sessions` turns the settings into a :class:`SessionPlan` once
per run; :meth:`SessionPlan.options` gives the :class:`~answerable.sdk.QueryOptions`
for one session of a pass.  Every pass uses the main model except dedupe,
which uses ``light_model`` when it is set.  The fix check always uses the
main model: a wrongly resolved thread hides a real defect.

Tools and isolation are not part of the plan: :data:`answerable.sdk._SESSION_LIMITS`
applies to every session whatever the settings say.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal, cast

from answerable.caps import RunBudget
from answerable.provider import provider_problems, session_env
from answerable.sdk import REVIEW_EFFORT, REVIEW_MODEL, Effort, QueryOptions, RunStats
from answerable.settings import Settings

if TYPE_CHECKING:
    from answerable.transcripts import TranscriptLog

Pass = Literal["review", "verify", "dedupe", "fix-check"]


class SetupError(ValueError):
    """The settings cannot run a Claude session; the message says why."""


@dataclass(frozen=True)
class SessionPlan:
    """The per-session options every pass of one run shares."""

    model: str = REVIEW_MODEL
    fallback_model: str | None = None
    light_model: str | None = None
    effort: Effort = REVIEW_EFFORT
    max_turns: int | None = None
    timeout_seconds: float | None = None
    env: Mapping[str, str] = field(default_factory=dict)
    # Context directories every session may also read (answerable.contextdirs).
    add_dirs: tuple[str, ...] = ()
    # Where every session's messages are written (debug_transcript_dir).
    transcripts: TranscriptLog | None = field(default=None, compare=False)

    def model_for(self, kind: Pass) -> str:
        """The model a session of *kind* runs on."""
        return self.light_model if kind == "dedupe" and self.light_model else self.model

    def options(
        self,
        kind: Pass,
        *,
        stats: RunStats,
        budget: RunBudget | None = None,
        share: int = 1,
    ) -> QueryOptions:
        """Options for one session of *kind*, one of *share* starting together.

        No resume or continue option exists on :class:`QueryOptions`, so every
        session starts fresh.
        """
        model = self.model_for(kind)
        fallback = self.fallback_model if self.fallback_model != model else None
        return QueryOptions(
            model=model,
            fallback_model=fallback,
            effort=self.effort,
            max_turns=self.max_turns,
            timeout_seconds=self.timeout_seconds,
            env=dict(self.env) or None,
            budget=budget if budget is not None and budget.limited else None,
            budget_share=max(share, 1),
            stats=stats,
            add_dirs=self.add_dirs,
            transcript=self.transcripts,
            transcript_label=kind,
        )


def setting_problems(settings: Settings) -> list[str]:
    """Why the model settings do not fit together; empty if they do."""
    problems: list[str] = []
    provider = settings.get_str("provider")
    model = settings.get_str("model") or (REVIEW_MODEL if provider == "anthropic" else "")
    fallback = settings.get_str("fallback_model")
    if fallback and fallback == model:
        problems.append("fallback-model must differ from model")
    return problems


def plan_sessions(
    settings: Settings,
    *,
    add_dirs: tuple[str, ...] = (),
    transcripts: TranscriptLog | None = None,
) -> SessionPlan:
    """The session plan for *settings*; every session may also read *add_dirs*,
    which must already be checked (:func:`answerable.contextdirs.resolve_context_dirs`),
    and writes its messages to *transcripts* when given.

    Raises :class:`SetupError` when the settings cannot work: a provider
    other than ``anthropic`` without ``model``, or ``fallback_model`` equal
    to the model.  The environment is not checked here
    (:func:`setup_problems` does that).
    """
    problems = setting_problems(settings)
    provider = settings.get_str("provider")
    if provider != "anthropic" and not settings.get_str("model"):
        problems.append(f"provider {provider} needs the model setting")
    if problems:
        raise SetupError("; ".join(problems))
    turns = settings.get_int("max_turns")
    minutes = settings.get_int("session_timeout_minutes")
    return SessionPlan(
        model=settings.get_str("model") or REVIEW_MODEL,
        fallback_model=settings.get_str("fallback_model") or None,
        light_model=settings.get_str("light_model") or None,
        effort=cast(Effort, settings.get_str("effort")),
        max_turns=turns if turns > 0 else None,
        timeout_seconds=minutes * 60.0 if minutes > 0 else None,
        env=session_env(settings),
        add_dirs=tuple(add_dirs),
        transcripts=transcripts,
    )


def setup_problems(settings: Settings, environ: Mapping[str, str] | None = None) -> list[str]:
    """Every reason the run's sessions could not start; empty if none.

    The model settings (:func:`setting_problems`) and the provider's
    environment (:func:`~answerable.provider.provider_problems`).
    """
    return [*setting_problems(settings), *provider_problems(settings, environ)]
