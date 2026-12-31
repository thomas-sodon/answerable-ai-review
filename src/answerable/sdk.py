"""Wrapper around claude_agent_sdk.query for the code review agent.

Provides QueryOptions, QueryResult, and a streaming query() function with
retries for transient failures; it keeps no session file log, which a CI run
does not need.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import logging
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, Literal

from claude_agent_sdk import ClaudeAgentOptions
from claude_agent_sdk import query as _query
from claude_agent_sdk.types import (
    AssistantMessage,
    RateLimitEvent,
    ResultMessage,
    ServerToolUseBlock,
    StreamEvent,
    TaskNotificationMessage,
    TaskProgressMessage,
    TaskStartedMessage,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from answerable.caps import RunBudget, SessionCapError, cap_of_subtype

if TYPE_CHECKING:
    from answerable.transcripts import TranscriptLog

logger = logging.getLogger("answerable")

_MAX_RETRIES = 3
_RETRY_BASE_DELAY = 1.0
_RETRY_BACKOFF_FACTOR = 2.0

# The reviewer's single model/effort setting: every review call uses this pair.
REVIEW_MODEL = "claude-opus-5-5"
# Mirrors the SDK's ClaudeAgentOptions.effort Literal; options reach the SDK
# through a dict[str, Any], so this alias is what lets mypy catch a typo.
Effort = Literal["low", "medium", "high", "xhigh", "max"]

REVIEW_EFFORT: Final[Effort] = "high"

# The only tools any session gets.
READ_ONLY_TOOLS: Final = ("Read", "Glob", "Grep")
# The CLI adds this tool itself when a session has an ``output_format``: calling
# it is how the model returns the structured answer.  Asked for JSON without one,
# the model sometimes tries the tool anyway.  The CLI refuses, and the model then
# answers in text.  The tool can only hand back an answer, so that is no reason
# to fail the run.
_STRUCTURED_OUTPUT_TOOL: Final = "StructuredOutput"
# Names a model makes up when it wraps its answer in a tool call, such as
# "JSON", "JSONResponse", "invoke" or "final_answer".  Only words of an answer,
# so no name of a tool that Claude Code has now or later gets by on being
# unknown here.
_ANSWER_NAME_RE: Final = re.compile(
    r"(?:json|structured|output|answer|respond|response|reply|result|results|findings|verdicts|invoke|"
    r"final|submit|return|[_-])+", re.IGNORECASE,
)
# How Claude Code refuses a call to a tool that does not exist.
_NO_SUCH_TOOL: Final = "No such tool available"
# Such calls, and calls to _STRUCTURED_OUTPUT_TOOL, that a session may make; nothing else would end a loop.
_MAX_REFUSED_CALLS: Final = 3

# Makes Claude Code load the CLAUDE.md files of added directories, whatever
# setting_sources says; set to "0" for every session that has added directories.
_ADD_DIR_CLAUDE_MD_VAR: Final = "CLAUDE_CODE_ADDITIONAL_DIRECTORIES_CLAUDE_MD"

# What every session runs with. The checkout and the prompt (PR text and diff)
# are written by whoever opened the PR, so neither may widen this.
#
# There is deliberately no ``allowed_tools``: allowing "Read" approves every
# path on the machine. Without it the CLI allows reads inside the working
# directory by itself and asks about any other path, symlinks resolved, and
# "dontAsk" turns that question into a refusal.
_SESSION_LIMITS: Final[dict[str, Any]] = {
    "tools": list(READ_ONLY_TOOLS),
    "permission_mode": "dontAsk",
    # No settings files, so no repository hooks, permissions or CLAUDE.md.
    "setting_sources": [],
    "strict_mcp_config": True,
    "skills": [],
    # Otherwise the CLI replaces "@/any/path" in the prompt with that file's
    # content, with no tool call and no permission check.
    "verbatim_prompts": True,
}


class DisallowedToolError(RuntimeError):
    """A session called a tool other than the ones it was given.

    Not raised for the first few refused calls to :data:`_STRUCTURED_OUTPUT_TOOL`
    or to a made-up tool that only wraps the answer (:func:`_is_harmless`).
    """


def _is_harmless(call: ToolCall) -> bool:
    """Whether *call*, to a tool the session was not given, is only the model's
    answer in the form of a call.  One that the API ran never is."""
    return not call.server and _ANSWER_NAME_RE.fullmatch(call.name) is not None


def _patch_sdk_stderr_drain() -> None:
    """Monkey-patch the SDK subprocess transport to drain stderr before raising.

    The SDK's ``SubprocessCLITransport._read_messages`` raises a ``ProcessError``
    immediately when the CLI exits non-zero, with a hardcoded message
    "Check stderr output for details".  But ``close()`` cancels the async stderr
    reader task before the ``stderr`` callback fires, so the actual error is lost.

    This patch replaces the post-exit error block to first let the stderr task
    finish (with a short timeout), then include any captured output in the
    ``ProcessError.stderr`` field.

    The patched names are SDK internals, so a release that moves or renames
    them skips the patch (logged at debug) instead of breaking the import.
    """
    try:
        from claude_agent_sdk._errors import ProcessError  # type: ignore[import-untyped]
        from claude_agent_sdk._internal.transport.subprocess_cli import (  # type: ignore[import-untyped]
            SubprocessCLITransport,
        )

        _original = SubprocessCLITransport._read_messages_impl  # type: ignore[attr-defined]
    except (ImportError, AttributeError):
        logger.debug(
            "SDK transport internals not found; skipping stderr-drain patch",
            exc_info=True,
        )
        return

    async def _patched_read_messages_impl(self: Any) -> Any:
        """Wrap _read_messages_impl to drain stderr before raising ProcessError."""
        try:
            async for msg in _original(self):
                yield msg
        except ProcessError:
            # Give the stderr reader a moment to finish before we lose it.
            # The SDK spawns the stderr reader as a detached ``TaskHandle``
            # (``self._stderr_task``); ``wait()`` lets it drain pipe-buffered
            # bytes through our callback. Uses asyncio.wait_for so a hung
            # reader cannot block the re-raise.
            if self._stderr_task is not None:
                with contextlib.suppress(TimeoutError, Exception):
                    await asyncio.wait_for(
                        self._stderr_task.wait(),
                        timeout=2.0,
                    )
            raise
        except Exception:
            raise

    SubprocessCLITransport._read_messages_impl = _patched_read_messages_impl  # type: ignore[attr-defined,method-assign]


_patch_sdk_stderr_drain()


# Subprocess exit codes that indicate permanent failure — never worth retrying.
# 2    — CLI usage error / invalid arguments
# 126  — command found but not executable
# 127  — command not found
# 137  — SIGKILL (OOM killer or forced termination)
_NON_TRANSIENT_EXIT_CODES: frozenset[int] = frozenset({2, 126, 127, 137})


def _is_transient(exc: Exception) -> bool:
    """Return True if the exception is likely transient and worth retrying."""
    msg = str(exc).lower()
    # Never retry auth-related errors.
    if any(kw in msg for kw in ("invalid api key", "unauthorized", "authentication failed", "permission denied")):
        return False
    # Structured subprocess exit code — prefer over fragile string matching.
    # Permanent failures (usage errors, OOM kills, missing CLI) skip retries.
    exit_code = getattr(exc, "exit_code", None)
    if isinstance(exit_code, int):
        return exit_code not in _NON_TRANSIENT_EXIT_CODES
    # Subprocess crashes / exit code failures (string fallback).
    if "exit code" in msg:
        return True
    # SDK <-> bundled CLI handshake stall: the CLI subprocess started but
    # never replied to a control request before the deadline.  Raised as a
    # bare ``Exception("Control request timeout: <subtype>")`` from
    # claude_agent_sdk._internal.query, so it has no exit_code and isn't a
    # ConnectionError — needs its own string match.
    if "control request timeout" in msg:
        return True
    # Contradictory CLI result: the bundled CLI flagged a result as
    # ``is_error`` while reporting ``subtype: success`` and no ``errors``, so
    # the SDK rewraps the trailing non-zero exit as a bare
    # ``Exception("Claude Code returned an error result: success")``
    # (claude_agent_sdk._internal.query). An error-that-is-also-success is a
    # spurious failure — typically rate-limit-adjacent — so re-run it.
    if "error result: success" in msg:
        return True
    if isinstance(exc, ConnectionError):
        return True
    return isinstance(exc, OSError) and exc.errno in (
        errno.ECONNRESET, errno.EPIPE, errno.ECONNREFUSED,
    )


def _extract_error_detail(exc: Exception) -> str:
    """Build a detailed error string, including subprocess stderr if available."""
    base = f"{type(exc).__name__}: {exc}"
    stderr = getattr(exc, "stderr", None)
    if stderr is None:
        return base
    if isinstance(stderr, bytes):
        stderr = stderr.decode(errors="replace")
    if stderr:
        return f"{base}\nstderr: {stderr}"
    return base


def _truncate(text: str, max_len: int = 500) -> str:
    """Truncate text for log output, appending total length if shortened."""
    if max_len <= 0:
        return ""
    if len(text) <= max_len:
        return text
    return text[:max_len] + f"... [{len(text)} chars total]"


@dataclass
class ToolCall:
    """Record of a tool invocation during a query."""

    name: str
    input: dict[str, Any]
    result: str | None = None
    is_error: bool = False
    server: bool = False  # The API ran it, so no refusal of Claude Code's stops it


@dataclass
class QueryUsage:
    """Usage statistics from the query."""

    total_tokens: int = 0
    tool_uses: int = 0
    duration_ms: int = 0
    total_cost_usd: float | None = None
    num_turns: int = 0


@dataclass
class RunStats:
    """Totals over every session of a run, including retried and failed ones.

    ``caps`` counts sessions stopped, or not started, by each cap
    (:mod:`answerable.caps`).  ``models`` counts sessions per model that
    served them, as the CLI reports (``ResultMessage.model_usage``), and
    ``fallback_sessions`` those the configured model did not serve, or the
    fallback model served in whole or in part.
    ``unreported_cost_sessions`` counts sessions that started but stopped
    before the CLI reported their cost (the timeout cap, a crash, a
    disallowed tool): each is in ``cost_usd`` at all it was allowed to spend
    (its ``max_budget_usd``), or not at all when it had no such cap.
    """

    sessions: int = 0
    tool_counts: Counter[str] = field(default_factory=Counter)
    cost_usd: float | None = None
    caps: Counter[str] = field(default_factory=Counter)
    models: Counter[str] = field(default_factory=Counter)
    fallback_sessions: int = 0
    unreported_cost_sessions: int = 0


@dataclass
class QueryOptions:
    """Vendor-neutral options for an SDK query.

    Tools and isolation are not options: see :data:`_SESSION_LIMITS`.
    """

    cwd: str | None = None
    max_turns: int | None = None
    model: str | None = None
    fallback_model: str | None = None
    effort: Effort | None = None
    output_format: dict[str, Any] | None = None
    max_budget_usd: float | None = None
    stats: RunStats | None = None  # Updated in place as sessions run
    # Set in the CLI's environment, over the inherited one (provider setup).
    env: dict[str, str] | None = None
    # Each attempt stops after this long (SessionCapError "timeout").
    timeout_seconds: float | None = None
    # The run's cost cap; each attempt reserves its share before it starts.
    budget: RunBudget | None = None
    budget_share: int = 1  # Sessions starting together that split the budget
    # Directories outside cwd the session may read (checked context_paths only).
    add_dirs: tuple[str, ...] = ()
    # Where each attempt's messages are written (debug_transcript_dir), and
    # the session's kind for the file's name.
    transcript: TranscriptLog | None = None
    transcript_label: str = "session"


@dataclass
class QueryResult:
    """Simplified result from a query call."""

    response: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: QueryUsage = field(default_factory=QueryUsage)
    rate_limit_events: list[str] = field(default_factory=list)
    structured_output: Any = None
    models: list[str] = field(default_factory=list)  # Models that served it, sorted

    def parse_json(self) -> Any:
        """Extract and parse JSON from the response.

        Handles responses where the model wraps JSON in markdown code blocks
        (e.g. ```json ... ```) or includes surrounding text.

        Raises ``json.JSONDecodeError`` if no valid JSON is found.
        """
        if self.structured_output is not None:
            return self.structured_output

        text = self.response.strip()

        # Try parsing the raw response first.
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass

        # Try extracting from a fenced code block.
        m = re.search(r"```(?:json)?\s*\n(.*?)\n\s*```", text, re.DOTALL)
        if m:
            try:
                return json.loads(m.group(1))
            except json.JSONDecodeError:
                pass  # Fall through to bracket extraction

        # Last resort: find the outermost { ... } or [ ... ].
        best: tuple[int, Any] | None = None
        for open_ch, close_ch in (("[", "]"), ("{", "}")):
            start = text.find(open_ch)
            end = text.rfind(close_ch)
            if start != -1 and end > start:
                try:
                    parsed = json.loads(text[start:end + 1])
                except json.JSONDecodeError:
                    continue
                span = end - start
                if best is None or span > best[0]:
                    best = (span, parsed)
        if best is not None:
            return best[1]

        raise json.JSONDecodeError("No JSON found in response", text, 0)


def _process_content_blocks(
    blocks: list[Any],
    tool_calls: list[ToolCall],
    tool_call_by_id: dict[str, ToolCall],
) -> None:
    """Process content blocks from assistant or user messages."""
    for block in blocks:
        if isinstance(block, ThinkingBlock):
            logger.debug("SDK thinking: %s", _truncate(block.thinking, 200))
        elif isinstance(block, TextBlock):
            logger.debug("SDK text: %s", _truncate(block.text, 300))
        elif isinstance(block, ToolUseBlock | ServerToolUseBlock):
            logger.info("SDK tool call: %s", block.name)
            logger.debug(
                "SDK tool input [%s]: %s",
                block.name,
                _truncate(str(block.input), 500),
            )
            tc = ToolCall(
                name=block.name, input=block.input, server=isinstance(block, ServerToolUseBlock),
            )
            tool_call_by_id[block.id] = tc
            tool_calls.append(tc)
        elif isinstance(block, ToolResultBlock):
            content_str = str(block.content) if block.content else ""
            is_error = bool(block.is_error)
            matched = tool_call_by_id.get(block.tool_use_id)
            tool_name = matched.name if matched else block.tool_use_id
            logger.info(
                "SDK tool result [%s]: %s%s",
                tool_name,
                "ERROR " if is_error else "",
                _truncate(content_str, 300),
            )
            if matched:
                matched.result = content_str
                matched.is_error = is_error


# Model IDs as the run record may hold them; anything else is left out.
_SAFE_MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@\[\]+-]{0,255}")


def _served_models(result: ResultMessage) -> tuple[list[str], set[str]]:
    """The models that served *result*'s session, and their canonical IDs.

    From ``model_usage``, keyed by the model as the CLI used it.  The CLI may
    also list a small model it used for chores, so callers compare against
    the configured model only.
    """
    usage = result.model_usage if isinstance(result.model_usage, dict) else {}
    keys = sorted(k for k in usage if isinstance(k, str) and _SAFE_MODEL_RE.fullmatch(k))
    canonical = {
        entry["canonicalModel"] for entry in usage.values()
        if isinstance(entry, dict) and isinstance(entry.get("canonicalModel"), str)
    }
    return keys, canonical


# A context-window suffix such as "[1m]": Claude Code drops it from the ID it
# calls the API with and reports in ``model_usage``.
_CONTEXT_SUFFIX_RE = re.compile(r"\[[^\[\]]*\]$")


def _base_model(model: str) -> str:
    """*model* without a context-window suffix."""
    return _CONTEXT_SUFFIX_RE.sub("", model)


def _record_models(
    stats: RunStats, result: ResultMessage, configured: str | None, fallback: str | None = None,
) -> list[str]:
    """Count the models that served *result* in *stats*; flag a substitute.

    A session is flagged when the configured model did not serve it, or when
    the *fallback* model served it in part: Claude Code switches to it
    mid-session, and the configured model is then listed too.  Other models
    are not flagged, as the CLI may list a small model it used for chores.
    """
    models, canonical = _served_models(result)
    stats.models.update(models)
    if not models:
        return models
    served = {_base_model(model) for model in (*models, *canonical)}
    configured_base = _base_model(configured) if configured else None
    if configured_base is not None and configured_base not in served:
        stats.fallback_sessions += 1
        logger.warning(
            "Session served by %s, not the configured model %s",
            ", ".join(models), _truncate(configured or "", 100),
        )
    elif fallback and _base_model(fallback) != configured_base and _base_model(fallback) in served:
        stats.fallback_sessions += 1
        logger.warning(
            "Session served in part by the fallback model %s, not only the configured model %s",
            _truncate(fallback, 100), _truncate(configured or "(default)", 100),
        )
    return models


def _unreported_cost(stats: RunStats, bound: float | None) -> None:
    """Count a session that stopped before the CLI reported its cost.

    It may have spent up to *bound*, its ``max_budget_usd``, which the CLI
    holds it to; so that is what it costs the run, and later sessions get
    only what is left.  Without a bound its cost is unknown.
    """
    stats.unreported_cost_sessions += 1
    if bound is not None:
        stats.cost_usd = (stats.cost_usd or 0.0) + float(bound)
        logger.warning(
            "Claude session stopped before it reported its cost; counting all of its share, $%.2f", bound,
        )
    else:
        logger.warning("Claude session stopped before it reported its cost; its cost is unknown")


def _session_cap(stats: RunStats, error: SessionCapError, *, retry: bool) -> SessionCapError:
    """Count *error* in *stats* and log it; returns it for ``raise``.
    *retry*: the attempt it stopped was a retry (:class:`SessionCapError`)."""
    error.retry = error.retry or retry
    stats.caps[error.kind] += 1
    logger.warning("Claude session: %s", error)
    return error


def sdk_versions() -> dict[str, str]:
    """The Agent SDK's version and its bundled Claude Code's, where known."""
    versions: dict[str, str] = {}
    try:
        from claude_agent_sdk import __version__ as sdk_version

        versions["sdk"] = str(sdk_version)
    except ImportError:  # pragma: no cover - every release has it
        pass
    try:
        from claude_agent_sdk._cli_version import __cli_version__  # type: ignore[import-untyped]

        versions["claude_code"] = str(__cli_version__)
    except ImportError:
        pass
    return versions


def _not_refused(tool_calls: list[ToolCall], given: set[str]) -> list[str]:
    """The tools outside *given* whose call Claude Code answered with anything
    but that there is no such tool."""
    return sorted({
        call.name for call in tool_calls
        if call.name not in given and call.result is not None
        and not (call.is_error and _NO_SUCH_TOOL in call.result)
    })


async def query(
    prompt: str,
    *,
    options: QueryOptions | None = None,
    system: str | None = None,
) -> QueryResult:
    """Run a claude_agent_sdk query and return the final result.

    Every session runs under :data:`_SESSION_LIMITS`.  A call to any other
    tool, even one the CLI refused, raises :class:`DisallowedToolError`, except
    to :data:`_STRUCTURED_OUTPUT_TOOL` or to a made-up tool that only wraps the
    answer: that is logged and the session goes on, up to
    :data:`_MAX_REFUSED_CALLS` times, as long as the CLI says that there is no
    such tool.

    A session stopped by ``max_turns``, by its share of the run's budget or
    by ``timeout_seconds`` raises :class:`~answerable.caps.SessionCapError`,
    and is not retried; so does an attempt the budget has no room for.  Its
    ``retry`` is set when the attempt stopped was a retry, which reserved
    from what was left once earlier attempts, and other sessions, had spent.
    Every attempt's reported cost is added to the stats either way; an
    attempt that started but stopped before the CLI reported a cost counts
    at its ``max_budget_usd`` (see :class:`RunStats`).
    """
    sdk_kwargs: dict[str, Any] = {"prompt": prompt}
    sdk_opts: dict[str, Any] = dict(_SESSION_LIMITS)
    opts = options if options is not None else QueryOptions()
    stats = opts.stats if opts.stats is not None else RunStats()
    given_tools = set(READ_ONLY_TOOLS)
    if system is not None:
        sdk_opts["system_prompt"] = system
    if opts.cwd is not None:
        sdk_opts["cwd"] = opts.cwd
    if opts.max_turns:  # 0 = no limit, as the CLI reads it
        sdk_opts["max_turns"] = opts.max_turns
    if opts.model is not None:
        sdk_opts["model"] = opts.model
    if opts.fallback_model and opts.fallback_model != opts.model:
        sdk_opts["fallback_model"] = opts.fallback_model
    if opts.effort is not None:
        sdk_opts["effort"] = opts.effort
    if opts.output_format is not None:
        sdk_opts["output_format"] = opts.output_format
        given_tools.add(_STRUCTURED_OUTPUT_TOOL)
    if opts.env:
        sdk_opts["env"] = dict(opts.env)
    if opts.add_dirs:
        # Readable without asking; _SESSION_LIMITS still applies (no settings
        # or skills are loaded from them).  Claude Code would load their
        # CLAUDE.md files when the job's environment sets this variable, so
        # the session's copy says no.
        sdk_opts["add_dirs"] = [str(d) for d in opts.add_dirs]
        sdk_opts["env"] = {**sdk_opts.get("env", {}), _ADD_DIR_CLAUDE_MD_VAR: "0"}

    stderr_lines: list[str] = []

    def _stderr_callback(line: str) -> None:
        stderr_lines.append(line)
        logger.warning("SDK CLI stderr: %s", line)

    sdk_opts["stderr"] = _stderr_callback

    last_exc: Exception | None = None
    attempt = 0
    while True:
        if attempt > 0:
            delay = _RETRY_BASE_DELAY * (_RETRY_BACKOFF_FACTOR ** (attempt - 1))
            logger.warning(
                "SDK query retry %d/%d after %.1fs: %s",
                attempt, _MAX_RETRIES, delay,
                _extract_error_detail(last_exc) if last_exc else "unknown",
            )
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                logger.warning("Retry sleep interrupted by stale cancel scope, continuing")

        # Recomputed per attempt, so a retry is held to what is left.
        try:
            reserved = opts.budget.reserve(opts.budget_share) if opts.budget is not None else None
        except SessionCapError as exc:
            raise _session_cap(stats, exc, retry=attempt > 0) from None
        attempt_opts = dict(sdk_opts)
        budgets = [b for b in (opts.max_budget_usd, reserved) if b is not None]
        if budgets:
            attempt_opts["max_budget_usd"] = round(min(budgets), 4)
        sdk_kwargs["options"] = ClaudeAgentOptions(**attempt_opts)

        stats.sessions += 1
        last: ResultMessage | None = None
        transcript = opts.transcript.start(opts.transcript_label) if opts.transcript is not None else None
        if transcript is not None:
            transcript.write(
                "start", kind=opts.transcript_label, attempt=attempt + 1,
                model=opts.model, fallback_model=opts.fallback_model, effort=opts.effort,
                max_turns=opts.max_turns, max_budget_usd=attempt_opts.get("max_budget_usd"),
                timeout_seconds=opts.timeout_seconds, structured=opts.output_format is not None,
                system=system, prompt=prompt,
            )
        failure: str | None = "interrupted"
        started = False  # The CLI sent a message, so it may have called the model
        try:
            tool_calls: list[ToolCall] = []
            tool_call_by_id: dict[str, ToolCall] = {}
            usage = QueryUsage()
            rate_limits: list[str] = []

            messages: Any = _query(**sdk_kwargs)
            deadline = asyncio.timeout(opts.timeout_seconds) if opts.timeout_seconds else None
            try:
                async with deadline if deadline is not None else contextlib.nullcontext():
                    async for message in messages:
                        started = True
                        if transcript is not None:
                            transcript.message(message)
                        if isinstance(message, AssistantMessage):
                            seen = len(tool_calls)
                            _process_content_blocks(
                                message.content, tool_calls, tool_call_by_id,
                            )
                            names = [call.name for call in tool_calls[seen:]]
                            stats.tool_counts.update(names)
                            unexpected = sorted(set(names) - given_tools)
                            if unexpected and all(
                                _is_harmless(call) for call in tool_calls if call.name not in given_tools
                            ) and sum(
                                call.name not in given_tools for call in tool_calls
                            ) <= _MAX_REFUSED_CALLS:
                                logger.warning(
                                    "Session tried to use %s, which it was not given; "
                                    "waiting for its answer in text", ", ".join(unexpected),
                                )
                            elif unexpected:
                                logger.error(
                                    "Session called a tool it was not given: %s",
                                    ", ".join(unexpected),
                                )
                                # Stops the CLI now, not when the generator is collected.
                                with contextlib.suppress(Exception):
                                    await messages.aclose()
                                raise DisallowedToolError(
                                    f"session called a tool it was not given: {', '.join(unexpected)}",
                                )
                        elif isinstance(message, UserMessage):
                            if isinstance(message.content, list):
                                _process_content_blocks(
                                    message.content, tool_calls, tool_call_by_id,
                                )
                            if ran := _not_refused(tool_calls, given_tools):
                                logger.error("A tool the session was not given was not refused: %s", ", ".join(ran))
                                with contextlib.suppress(Exception):
                                    await messages.aclose()
                                raise DisallowedToolError(
                                    f"a tool the session was not given was not refused: {', '.join(ran)}",
                                )
                        elif isinstance(message, TaskStartedMessage):
                            logger.debug("SDK task started: %s", message.description)
                        elif isinstance(message, TaskProgressMessage):
                            _log_progress(message, usage)
                        elif isinstance(message, TaskNotificationMessage):
                            logger.info("SDK task %s: %s", message.status, message.summary)
                        elif isinstance(message, RateLimitEvent):
                            info = message.rate_limit_info
                            status = getattr(info, "status", None) if info is not None else None
                            status_str = status if status is not None else (str(info) if info is not None else "unknown")
                            logger.warning("SDK rate limit: %s", status_str)
                            rate_limits.append(status_str)
                        elif isinstance(message, StreamEvent):
                            logger.debug("SDK stream event")
                        elif isinstance(message, ResultMessage):
                            last = message
            except TimeoutError:
                if deadline is None or not deadline.expired():
                    raise
                with contextlib.suppress(Exception):
                    await messages.aclose()
                raise _session_cap(stats, SessionCapError(
                    "timeout", f"no result within {opts.timeout_seconds:g}s",
                ), retry=attempt > 0) from None

            failure = None
            if last is None:
                return QueryResult(
                    response="", tool_calls=tool_calls, usage=usage,
                    rate_limit_events=rate_limits,
                )
            cap = cap_of_subtype(last.subtype) if last.is_error else None
            if cap is not None:
                # The CLI reported the cap but did not end with an error.
                failure = "SessionCapError"
                raise _session_cap(
                    stats, SessionCapError(cap, f"after {last.num_turns} turn(s)"), retry=attempt > 0,
                )

            usage.total_cost_usd = last.total_cost_usd
            usage.num_turns = last.num_turns
            usage.duration_ms = last.duration_ms
            if last.usage and isinstance(last.usage, dict):
                usage.total_tokens = last.usage.get("total_tokens", usage.total_tokens)
                usage.tool_uses = last.usage.get("tool_uses", usage.tool_uses)

            cost_str = (
                f"${last.total_cost_usd:.4f}"
                if last.total_cost_usd is not None
                else "N/A"
            )
            logger.info(
                "SDK query complete: %d turns, %dms, cost=%s",
                last.num_turns,
                last.duration_ms,
                cost_str,
            )

            return QueryResult(
                response=last.result or "",
                tool_calls=tool_calls,
                usage=usage,
                rate_limit_events=rate_limits,
                structured_output=last.structured_output,
                models=_served_models(last)[0],
            )
        except (DisallowedToolError, SessionCapError) as exc:
            failure = type(exc).__name__
            raise
        except Exception as exc:
            failure = type(exc).__name__
            # The SDK raises ResultError (with the result's subtype) after a
            # session the CLI stopped at a cap; older SDKs a plain ProcessError
            # after the error result.  Neither is worth a retry.
            cap = cap_of_subtype(getattr(exc, "subtype", None))
            if cap is None and last is not None and last.is_error:
                cap = cap_of_subtype(last.subtype)
            if cap is not None:
                turns = f"after {last.num_turns} turn(s)" if last is not None else ""
                raise _session_cap(stats, SessionCapError(cap, turns), retry=attempt > 0) from exc
            last_exc = exc
            if stderr_lines:
                joined = "\n".join(stderr_lines)
                logger.error(
                    "SDK CLI stderr captured (%d lines):\n%s",
                    len(stderr_lines), joined,
                )
                # Always overwrite: the SDK sets ProcessError.stderr to
                # the useless placeholder "Check stderr output for
                # details" which is truthy but carries no diagnostic
                # value.  Callback-captured lines are always more useful.
                exc.stderr = joined  # type: ignore[attr-defined]
                stderr_lines.clear()
            if not _is_transient(exc) or attempt == _MAX_RETRIES:
                raise
            attempt += 1
        finally:
            if transcript is not None:
                transcript.close(failure)
            if last is not None:
                if last.total_cost_usd is not None:
                    stats.cost_usd = (stats.cost_usd or 0.0) + last.total_cost_usd
                _record_models(stats, last, opts.model, sdk_opts.get("fallback_model"))
            elif started:
                _unreported_cost(stats, attempt_opts.get("max_budget_usd"))
            if opts.budget is not None:
                opts.budget.release(reserved)


def _log_progress(message: TaskProgressMessage, usage: QueryUsage) -> None:
    """Log a progress message and keep its counts in *usage*."""
    msg_usage = message.usage or {}
    total_tokens = msg_usage.get("total_tokens", 0) if isinstance(msg_usage, dict) else 0
    tool_uses = msg_usage.get("tool_uses", 0) if isinstance(msg_usage, dict) else 0
    duration_ms = msg_usage.get("duration_ms", 0) if isinstance(msg_usage, dict) else 0
    logger.info(
        "SDK progress: %d tokens, %d tool uses, %dms%s",
        total_tokens,
        tool_uses,
        duration_ms,
        f", last tool: {message.last_tool_name}"
        if message.last_tool_name
        else "",
    )
    usage.total_tokens = total_tokens
    usage.tool_uses = tool_uses
    usage.duration_ms = duration_ms
