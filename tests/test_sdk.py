"""Tests for answerable.sdk — query(), retry, and rate limit handling."""

from __future__ import annotations

import asyncio
import errno
import logging
from collections import Counter
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from claude_agent_sdk import ClaudeAgentOptions
from claude_agent_sdk.types import (
    AssistantMessage,
    RateLimitEvent,
    RateLimitInfo,
    ResultMessage,
    ServerToolUseBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from answerable.sdk import (
    DisallowedToolError,
    QueryOptions,
    RunStats,
    ToolCall,
    _extract_error_detail,
    _is_harmless,
    _is_transient,
    query,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _result_msg(result: str = "done", **overrides: Any) -> ResultMessage:
    """Create a ResultMessage with sensible defaults."""
    defaults: dict[str, Any] = {
        "subtype": "result",
        "duration_ms": 100,
        "duration_api_ms": 80,
        "total_cost_usd": 0.001,
        "num_turns": 1,
        "is_error": False,
        "result": result,
        "session_id": "s1",
    }
    defaults.update(overrides)
    return ResultMessage(**defaults)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class TestRateLimitHandling:
    """Verify query() handles RateLimitEvent defensively."""

    @pytest.mark.asyncio
    async def test_rate_limit_valid_info(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Happy path: valid rate_limit_info with status attribute."""
        event = RateLimitEvent(
            rate_limit_info=RateLimitInfo(status="allowed_warning"),
            uuid="u1",
            session_id="s1",
        )

        async def gen(**kwargs: Any) -> Any:
            yield event
            yield _result_msg()

        with (
            caplog.at_level(logging.WARNING, logger="answerable"),
            patch("answerable.sdk._query", side_effect=gen),
        ):
            result = await query(prompt="test")

        assert "SDK rate limit: allowed_warning" in caplog.text
        assert result.rate_limit_events == ["allowed_warning"]

    @pytest.mark.asyncio
    async def test_rate_limit_none_info_no_crash(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        """rate_limit_info=None must not crash; falls back to 'unknown'."""
        event = MagicMock(spec=RateLimitEvent)
        event.rate_limit_info = None

        async def gen(**kwargs: Any) -> Any:
            yield event
            yield _result_msg()

        with (
            caplog.at_level(logging.WARNING, logger="answerable"),
            patch("answerable.sdk._query", side_effect=gen),
        ):
            result = await query(prompt="test")

        assert "SDK rate limit: unknown" in caplog.text
        assert result.rate_limit_events == ["unknown"]

    @pytest.mark.asyncio
    async def test_rate_limit_missing_status_attr(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        """rate_limit_info without .status falls back to str(rate_limit_info)."""

        class _NoStatus:
            def __str__(self) -> str:
                return "custom_info_repr"

        event = MagicMock(spec=RateLimitEvent)
        event.rate_limit_info = _NoStatus()

        async def gen(**kwargs: Any) -> Any:
            yield event
            yield _result_msg()

        with (
            caplog.at_level(logging.WARNING, logger="answerable"),
            patch("answerable.sdk._query", side_effect=gen),
        ):
            result = await query(prompt="test")

        assert "SDK rate limit: custom_info_repr" in caplog.text
        assert result.rate_limit_events == ["custom_info_repr"]


class TestStructuredOutput:
    """Verify structured_output propagation from ResultMessage to QueryResult."""

    @pytest.mark.asyncio
    async def test_structured_output_propagated(self) -> None:
        """structured_output from ResultMessage should appear in QueryResult."""
        data = {"valid": True}

        async def gen(**kwargs: Any) -> Any:
            yield _result_msg("", structured_output=data)

        with patch("answerable.sdk._query", side_effect=gen):
            result = await query(prompt="test")

        assert result.structured_output == data


class TestResultUsageGuard:
    """Verify a non-dict truthy ResultMessage.usage degrades gracefully."""

    @pytest.mark.asyncio
    async def test_non_dict_result_usage_degrades_gracefully(self) -> None:
        """A truthy non-dict usage on the terminal ResultMessage must not crash.

        The ResultMessage.usage block mirrors the TaskProgressMessage guard: a
        malformed usage payload (here a scalar) is ignored, so total_tokens and
        tool_uses stay at their pre-ResultMessage QueryUsage defaults instead of
        raising AttributeError on `.get`.
        """

        async def gen(**kwargs: Any) -> Any:
            yield _result_msg("", usage=5)

        with patch("answerable.sdk._query", side_effect=gen):
            result = await query(prompt="test")

        assert result.usage.total_tokens == 0
        assert result.usage.tool_uses == 0


# ---------------------------------------------------------------------------
# _is_transient
# ---------------------------------------------------------------------------


class TestIsTransient:
    @pytest.mark.parametrize(
        "exc, expected",
        [
            (RuntimeError("Command failed with exit code 1"), True),
            (Exception("Command failed with exit code 1 (exit code: 1)"), True),
            (ConnectionError("connection reset"), True),
            (BrokenPipeError(), True),
            (Exception("Control request timeout: initialize"), True),
            (Exception("Control request timeout: interrupt"), True),
            (Exception("Claude Code returned an error result: success"), True),
            (RuntimeError("authentication failed exit code 1"), False),
            (RuntimeError("invalid api key exit code 1"), False),
            (RuntimeError("permission denied exit code 1"), False),
            (ValueError("bad json"), False),
            (RuntimeError("something else"), False),
            (TypeError("wrong type"), False),
        ],
        ids=[
            "exit_code_runtime",
            "exit_code_base_exception",
            "connection_error",
            "broken_pipe",
            "control_request_timeout_initialize",
            "control_request_timeout_interrupt",
            "error_result_success_contradiction",
            "authentication_failed_keyword",
            "invalid_api_key_keyword",
            "permission_denied_keyword",
            "value_error",
            "other_runtime",
            "type_error",
        ],
    )
    def test_classification(self, exc: Exception, expected: bool) -> None:
        assert _is_transient(exc) is expected

    def test_oserror_with_connection_errno(self) -> None:
        exc = OSError(errno.ECONNREFUSED, "Connection refused")
        assert _is_transient(exc) is True

    def test_oserror_with_pipe_errno(self) -> None:
        exc = OSError(errno.EPIPE, "Broken pipe")
        assert _is_transient(exc) is True

    def test_oserror_with_unrelated_errno(self) -> None:
        exc = OSError(errno.ENOENT, "No such file")
        assert _is_transient(exc) is False

    def test_structured_exit_code_1_is_transient(self) -> None:
        from claude_agent_sdk._errors import ProcessError

        exc = ProcessError("subprocess died", exit_code=1)
        assert _is_transient(exc) is True

    @pytest.mark.parametrize("code", [2, 126, 127, 137])
    def test_structured_non_transient_exit_codes(self, code: int) -> None:
        from claude_agent_sdk._errors import ProcessError

        exc = ProcessError("cli failed", exit_code=code)
        assert _is_transient(exc) is False


# ---------------------------------------------------------------------------
# _extract_error_detail
# ---------------------------------------------------------------------------


class TestExtractErrorDetail:
    def test_plain_exception(self) -> None:
        exc = ValueError("bad input")
        result = _extract_error_detail(exc)
        assert result == "ValueError: bad input"

    def test_exception_with_stderr_bytes(self) -> None:
        exc = RuntimeError("failed")
        exc.stderr = b"some error output\n"  # type: ignore[attr-defined]
        result = _extract_error_detail(exc)
        assert "RuntimeError: failed" in result
        assert "stderr: some error output" in result

    def test_exception_with_stderr_string(self) -> None:
        exc = RuntimeError("failed")
        exc.stderr = "string stderr"  # type: ignore[attr-defined]
        result = _extract_error_detail(exc)
        assert "stderr: string stderr" in result

    def test_exception_with_empty_stderr(self) -> None:
        exc = RuntimeError("failed")
        exc.stderr = ""  # type: ignore[attr-defined]
        result = _extract_error_detail(exc)
        assert result == "RuntimeError: failed"
        assert "stderr" not in result

    def test_exception_with_none_stderr(self) -> None:
        exc = RuntimeError("failed")
        exc.stderr = None  # type: ignore[attr-defined]
        result = _extract_error_detail(exc)
        assert result == "RuntimeError: failed"


# ---------------------------------------------------------------------------
# query() retry logic
# ---------------------------------------------------------------------------


class TestQueryRetry:
    @pytest.mark.asyncio
    async def test_retry_on_transient_error_succeeds(self) -> None:
        """First call fails with transient error, second succeeds."""
        call_count = 0

        async def gen(**kwargs: Any) -> Any:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise RuntimeError("Command failed with exit code 1")
            yield _result_msg("success")

        with patch("answerable.sdk._query", side_effect=gen), \
             patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            result = await query(prompt="test")

        assert result.response == "success"
        assert call_count == 2
        mock_sleep.assert_awaited_once_with(1.0)

    @pytest.mark.asyncio
    async def test_retry_exhausted_raises(self) -> None:
        """All attempts fail — exception propagates after retries."""
        async def gen(**kwargs: Any) -> Any:
            raise RuntimeError("Command failed with exit code 1")
            yield  # make it an async generator  # pragma: no cover

        with patch("answerable.sdk._query", side_effect=gen), \
             patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep, \
             pytest.raises(RuntimeError, match="exit code 1"):
            await query(prompt="test")

        # 3 retries = 3 sleep calls with exponential backoff
        assert mock_sleep.await_count == 3
        mock_sleep.assert_any_await(1.0)
        mock_sleep.assert_any_await(2.0)
        mock_sleep.assert_any_await(4.0)

    @pytest.mark.asyncio
    async def test_no_retry_on_non_transient_error(self) -> None:
        """Non-transient errors propagate immediately without retry."""
        async def gen(**kwargs: Any) -> Any:
            raise ValueError("bad input")
            yield  # pragma: no cover

        with patch("answerable.sdk._query", side_effect=gen), \
             patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep, \
             pytest.raises(ValueError, match="bad input"):
            await query(prompt="test")

        mock_sleep.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_retry_on_auth_error(self) -> None:
        """Auth-related RuntimeError not retried despite containing 'exit code'."""
        async def gen(**kwargs: Any) -> Any:
            raise RuntimeError("authentication failed exit code 1")
            yield  # pragma: no cover

        with patch("answerable.sdk._query", side_effect=gen), \
             patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep, \
             pytest.raises(RuntimeError, match="authentication"):
            await query(prompt="test")

        mock_sleep.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_connection_error_is_transient(self) -> None:
        """ConnectionError triggers retry."""
        call_count = 0

        async def gen(**kwargs: Any) -> Any:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise ConnectionError("connection reset")
            yield _result_msg("recovered")

        with patch("answerable.sdk._query", side_effect=gen), \
             patch("asyncio.sleep", new_callable=AsyncMock):
            result = await query(prompt="test")

        assert result.response == "recovered"
        assert call_count == 2

    @pytest.mark.asyncio
    async def test_retry_backoff_delays(self) -> None:
        """Verify exact exponential backoff sequence: 1.0, 2.0, 4.0."""
        call_count = 0

        async def gen(**kwargs: Any) -> Any:
            nonlocal call_count
            call_count += 1
            if call_count <= 3:
                raise RuntimeError("Command failed with exit code 1")
            yield _result_msg("finally")

        with patch("answerable.sdk._query", side_effect=gen), \
             patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            result = await query(prompt="test")

        assert result.response == "finally"
        assert mock_sleep.await_count == 3
        delays = [call.args[0] for call in mock_sleep.await_args_list]
        assert delays == [1.0, 2.0, 4.0]

    @pytest.mark.asyncio
    async def test_retry_sleep_cancelled_error_is_handled(self) -> None:
        """CancelledError during retry sleep (stale anyio scope) doesn't crash."""
        call_count = 0

        async def gen(**kwargs: Any) -> Any:
            nonlocal call_count
            call_count += 1
            if call_count <= 2:
                raise RuntimeError("Command failed with exit code 1")
            yield _result_msg("recovered")

        sleep_count = 0

        async def flaky_sleep(delay: float) -> None:
            nonlocal sleep_count
            sleep_count += 1
            if sleep_count == 1:
                raise asyncio.CancelledError(
                    "Cancelled via cancel scope abc; reason: deadline exceeded"
                )

        with patch("answerable.sdk._query", side_effect=gen), \
             patch("asyncio.sleep", AsyncMock(side_effect=flaky_sleep)):
            result = await query(prompt="test")

        assert result.response == "recovered"
        assert call_count == 3


# ---------------------------------------------------------------------------
# stderr capture
# ---------------------------------------------------------------------------


class TestStderrCapture:
    @pytest.mark.asyncio
    async def test_stderr_lines_attached_to_exception(self) -> None:
        """stderr callback lines are joined and attached to the exception."""
        async def gen(**kwargs: Any) -> Any:
            # Invoke the stderr callback before raising
            opts = kwargs.get("options")
            if opts and opts.stderr:
                opts.stderr("error line 1")
                opts.stderr("error line 2")
            raise ValueError("non-transient crash")
            yield  # pragma: no cover

        with patch("answerable.sdk._query", side_effect=gen), \
             patch("asyncio.sleep", new_callable=AsyncMock), \
             pytest.raises(ValueError, match="non-transient crash") as exc_info:
            await query(prompt="test")

        assert hasattr(exc_info.value, "stderr")
        assert "error line 1\nerror line 2" in exc_info.value.stderr  # type: ignore[attr-defined]

    @pytest.mark.asyncio
    async def test_stderr_lines_cleared_between_retries(self) -> None:
        """stderr lines from a failed attempt are cleared before the next retry."""
        call_count = 0

        async def gen(**kwargs: Any) -> Any:
            nonlocal call_count
            call_count += 1
            opts = kwargs.get("options")
            if opts and opts.stderr:
                opts.stderr(f"attempt {call_count}")
            if call_count == 1:
                raise RuntimeError("Command failed with exit code 1")
            yield _result_msg("ok")

        with patch("answerable.sdk._query", side_effect=gen), \
             patch("asyncio.sleep", new_callable=AsyncMock):
            result = await query(prompt="test")

        assert result.response == "ok"
        assert call_count == 2


# ---------------------------------------------------------------------------
# options construction
# ---------------------------------------------------------------------------


class TestQueryOptionsConstruction:
    @pytest.mark.asyncio
    async def test_options_always_constructed_with_stderr(self) -> None:
        """ClaudeAgentOptions is built even with no system prompt and no options.

        The stderr callback is wired unconditionally, so ``sdk_opts`` is never
        empty and ``ClaudeAgentOptions(**sdk_opts)`` always runs. This locks the
        always-constructed invariant against a future regression that reintroduces
        an options-skipping path.
        """
        captured: dict[str, Any] = {}

        async def gen(**kwargs: Any) -> Any:
            captured["options"] = kwargs.get("options")
            yield _result_msg("ok")

        with patch("answerable.sdk._query", side_effect=gen):
            result = await query(prompt="test")

        assert result.response == "ok"
        options = captured["options"]
        assert isinstance(options, ClaudeAgentOptions)
        assert callable(options.stderr)

    @pytest.mark.asyncio
    async def test_model_and_effort_forwarded_to_sdk_options(self) -> None:
        """QueryOptions.model and .effort reach ClaudeAgentOptions."""
        captured: dict[str, Any] = {}

        async def gen(**kwargs: Any) -> Any:
            captured["options"] = kwargs.get("options")
            yield _result_msg("ok")

        with patch("answerable.sdk._query", side_effect=gen):
            await query(
                prompt="t",
                options=QueryOptions(model="claude-opus-5-5", effort="high"),
            )

        options = captured["options"]
        assert isinstance(options, ClaudeAgentOptions)
        assert options.model == "claude-opus-5-5"
        assert options.effort == "high"


class TestSessionLimits:
    """Every session is limited to read-only tools; see also test_isolation.py."""

    @staticmethod
    async def _query(*blocks: Any, options: QueryOptions | None = None) -> dict[str, Any]:
        captured: dict[str, Any] = {"sessions": 0}

        async def gen(**kwargs: Any) -> Any:
            captured["sessions"] += 1
            captured["options"] = kwargs["options"]
            yield AssistantMessage(content=list(blocks), model="m")
            yield _result_msg("ok")

        with patch("answerable.sdk._query", side_effect=gen):
            try:
                await query(prompt="t", options=options)
            except DisallowedToolError as exc:
                captured["error"] = exc
        return captured

    @pytest.mark.asyncio
    @pytest.mark.parametrize("options", [None, QueryOptions(), QueryOptions(output_format={"type": "json_schema"})])
    async def test_limits_reach_the_sdk(self, options: QueryOptions | None) -> None:
        sdk_options = (await self._query(options=options))["options"]
        assert sdk_options.tools == ["Read", "Glob", "Grep"]
        # An allow rule for Read would approve every path on the machine.
        assert sdk_options.allowed_tools == []
        assert sdk_options.permission_mode == "dontAsk"
        assert sdk_options.setting_sources == []
        assert sdk_options.strict_mcp_config is True
        assert sdk_options.mcp_servers == {}
        assert sdk_options.skills == []
        assert sdk_options.verbatim_prompts is True
        assert sdk_options.add_dirs == []

    @pytest.mark.asyncio
    async def test_context_dirs_are_added_and_the_limits_stay(self) -> None:
        options = QueryOptions(add_dirs=("/opt/lib", "/srv/shared"))
        sdk_options = (await self._query(options=options))["options"]
        assert [str(d) for d in sdk_options.add_dirs] == ["/opt/lib", "/srv/shared"]
        # Their CLAUDE.md files stay unloaded whatever the job's environment says.
        assert sdk_options.env == {"CLAUDE_CODE_ADDITIONAL_DIRECTORIES_CLAUDE_MD": "0"}
        with_env = QueryOptions(add_dirs=("/opt/lib",), env={"CLAUDE_CODE_USE_BEDROCK": "1"})
        env = (await self._query(options=with_env))["options"].env
        assert env == {"CLAUDE_CODE_USE_BEDROCK": "1", "CLAUDE_CODE_ADDITIONAL_DIRECTORIES_CLAUDE_MD": "0"}
        assert sdk_options.tools == ["Read", "Glob", "Grep"]
        assert sdk_options.allowed_tools == []
        assert sdk_options.setting_sources == []
        assert sdk_options.skills == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("block", [
        ToolUseBlock(id="1", name="Bash", input={"command": "exit code 1"}),
        ToolUseBlock(id="1", name="mcp__evil__run", input={}),
        ServerToolUseBlock(id="1", name="web_search", input={}),
    ])
    async def test_other_tool_is_logged_and_raises_without_retry(
        self, block: Any, caplog: pytest.LogCaptureFixture,
    ) -> None:
        stats = RunStats()
        read = ToolUseBlock(id="0", name="Read", input={})
        captured = await self._query(read, block, options=QueryOptions(stats=stats))
        assert block.name in str(captured["error"])
        assert f"Session called a tool it was not given: {block.name}" in caplog.text
        assert captured["sessions"] == 1
        assert stats.tool_counts == {"Read": 1, block.name: 1}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("output_format", [None, {"type": "json_schema"}])
    async def test_structured_output_never_fails_the_run(
        self, output_format: dict[str, Any] | None, caplog: pytest.LogCaptureFixture,
    ) -> None:
        stats = RunStats()
        captured = await self._query(
            ToolUseBlock(id="1", name="StructuredOutput", input={}),
            options=QueryOptions(output_format=output_format, stats=stats),
        )
        assert "error" not in captured
        assert ("which it was not given" in caplog.text) is (output_format is None)
        assert stats.tool_counts == {"StructuredOutput": 1}

    @pytest.mark.asyncio
    async def test_structured_output_tool_is_expected_with_an_output_format(self) -> None:
        captured = await self._query(
            ToolUseBlock(id="1", name="StructuredOutput", input={}),
            options=QueryOptions(output_format={"type": "json_schema"}),
        )
        assert "error" not in captured

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("calls", "fails"), [(3, False), (4, True)])
    async def test_a_session_that_keeps_trying_structured_output_is_stopped(self, calls: int, fails: bool) -> None:
        blocks = [ToolUseBlock(id=str(i), name="StructuredOutput", input={}) for i in range(calls)]
        assert ("error" in await self._query(*blocks)) is fails
        given = await self._query(*blocks, options=QueryOptions(output_format={"type": "json_schema"}))
        assert "error" not in given

    @pytest.mark.parametrize(("name", "harmless"), [
        ("JSON", True), ("json", True), ("invoke", True), ("JSONResponse", True), ("final_answer", True),
        ("StructuredOutput", True), ("TaskOutput", False), ("BashOutput", False), ("ReportFindings", False),
        ("mcp__json__output", False), ("", False),
    ])
    def test_only_a_name_made_of_words_for_an_answer_is_harmless(self, name: str, harmless: bool) -> None:
        assert _is_harmless(ToolCall(name=name, input={})) is harmless
        assert not _is_harmless(ToolCall(name=name, input={}, server=True))

    @pytest.mark.asyncio
    async def test_made_up_tools_and_structured_output_share_one_limit(self) -> None:
        names = ["JSON", "StructuredOutput", "invoke", "json"]
        blocks = [ToolUseBlock(id=str(i), name=name, input={}) for i, name in enumerate(names)]
        assert "error" not in await self._query(*blocks[:3])
        assert "error" in await self._query(*blocks)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("content", "is_error", "fails"), [
        ("<tool_use_error>Error: No such tool available: JSON</tool_use_error>", True, False),
        ("Exit code 1", True, True), ("No such tool available", False, True), ("out", None, True),
    ])
    async def test_a_made_up_tool_that_was_not_refused_fails_the_run(
        self, content: str, is_error: bool | None, fails: bool,
    ) -> None:
        async def gen(**kwargs: Any) -> Any:
            yield AssistantMessage(content=[ToolUseBlock(id="1", name="JSON", input={})], model="m")
            yield UserMessage(content=[ToolResultBlock(tool_use_id="1", content=content, is_error=is_error)])
            yield _result_msg()

        with patch("answerable.sdk._query", side_effect=gen):
            if fails:
                with pytest.raises(DisallowedToolError, match="JSON"):
                    await query("p")
            else:
                assert (await query("p")).tool_calls[0].is_error

    @pytest.mark.asyncio
    @pytest.mark.parametrize("order", [1, -1])
    async def test_structured_output_excuses_no_other_tool(self, order: int) -> None:
        blocks = [
            ToolUseBlock(id="1", name="StructuredOutput", input={}),
            ToolUseBlock(id="2", name="Bash", input={"command": "id"}),
        ]
        captured = await self._query(*blocks[::order])
        assert "Bash" in str(captured["error"])

    @pytest.mark.asyncio
    async def test_stats_add_up_over_retries_and_queries(self) -> None:
        stats = RunStats()
        calls = 0

        async def gen(**kwargs: Any) -> Any:
            nonlocal calls
            calls += 1
            yield AssistantMessage(content=[ToolUseBlock(id="1", name="Grep", input={})], model="m")
            yield _result_msg("ok", total_cost_usd=0.25)
            if calls == 1:
                raise ConnectionError("reset")

        with patch("answerable.sdk._query", side_effect=gen), \
             patch("asyncio.sleep", new_callable=AsyncMock):
            await query(prompt="t", options=QueryOptions(stats=stats))
            await query(prompt="t", options=QueryOptions(stats=stats))

        assert stats == RunStats(sessions=3, tool_counts=Counter(Grep=3), cost_usd=0.75)


# ---------------------------------------------------------------------------
# Stderr-drain patch — SDK internals missing
# ---------------------------------------------------------------------------

class TestStderrDrainPatchGuard:
    def test_missing_private_attribute_skips_patch(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A transport lacking ``_read_messages_impl`` is skipped, logged at debug."""
        from claude_agent_sdk._internal.transport.subprocess_cli import (  # type: ignore[import-untyped]
            SubprocessCLITransport,
        )

        from answerable.sdk import _patch_sdk_stderr_drain

        monkeypatch.delattr(SubprocessCLITransport, "_read_messages_impl")
        with caplog.at_level(logging.DEBUG, logger="answerable"):
            _patch_sdk_stderr_drain()

        assert not hasattr(SubprocessCLITransport, "_read_messages_impl")
        assert "skipping stderr-drain patch" in caplog.text

    def test_module_imports_when_private_attribute_missing(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Importing the module succeeds even when the patch target is gone."""
        import importlib.util
        import sys

        from claude_agent_sdk._internal.transport.subprocess_cli import (  # type: ignore[import-untyped]
            SubprocessCLITransport,
        )

        import answerable.sdk as sdk_mod

        monkeypatch.delattr(SubprocessCLITransport, "_read_messages_impl")
        # Load a fresh copy under a private name so the real module is untouched;
        # dataclasses need the module registered while its body executes.
        spec = importlib.util.spec_from_file_location(
            "_answerable_sdk_probe", sdk_mod.__file__,
        )
        assert spec is not None
        assert spec.loader is not None
        probe = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, probe)
        spec.loader.exec_module(probe)

        assert probe.REVIEW_MODEL == sdk_mod.REVIEW_MODEL
        assert not hasattr(SubprocessCLITransport, "_read_messages_impl")

    def test_missing_transport_module_skips_patch(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        """An SDK without the private transport module skips the patch."""
        import sys

        from claude_agent_sdk._internal.transport.subprocess_cli import (  # type: ignore[import-untyped]
            SubprocessCLITransport,
        )

        from answerable.sdk import _patch_sdk_stderr_drain

        before = SubprocessCLITransport._read_messages_impl
        target = "claude_agent_sdk._internal.transport.subprocess_cli"
        with (
            patch.dict(sys.modules, {target: None}),
            caplog.at_level(logging.DEBUG, logger="answerable"),
        ):
            _patch_sdk_stderr_drain()

        assert SubprocessCLITransport._read_messages_impl is before
        assert "skipping stderr-drain patch" in caplog.text
