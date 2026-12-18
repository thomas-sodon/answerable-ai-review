"""Session transcripts (debug_transcript_dir, answerable.transcripts)."""

from __future__ import annotations

import json
import logging
import math
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from claude_agent_sdk.types import AssistantMessage, ResultMessage, TextBlock, ToolUseBlock

from answerable import transcripts as transcripts_mod
from answerable.sdk import DisallowedToolError, QueryOptions, RunStats, query
from answerable.sessions import SessionPlan
from answerable.transcripts import TranscriptLog, scrubbed

SECRET = "ghp_" + "c" * 36


def _lines(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def _result_msg(result: str = "done") -> ResultMessage:
    return ResultMessage(
        subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1,
        session_id="s", total_cost_usd=0.01, result=result,
    )


def _assistant(*blocks: Any) -> AssistantMessage:
    return AssistantMessage(content=list(blocks), model="m")


class TestScrubbed:
    def test_dataclasses_become_objects(self) -> None:
        message = _assistant(TextBlock(text=f"hi {SECRET}"), ToolUseBlock(id="1", name="Read", input={"p": "x"}))
        data = scrubbed(message)
        assert data["_type"] == "AssistantMessage"
        assert data["content"][0]["_type"] == "TextBlock" and SECRET not in json.dumps(data)
        assert data["content"][1]["input"] == {"p": "x"}
        json.dumps(data)

    def test_every_string_is_scrubbed(self) -> None:
        data = scrubbed({f"k{SECRET}": [SECRET, (SECRET,), {SECRET}]})
        assert SECRET not in json.dumps(data)

    def test_odd_values(self) -> None:
        assert scrubbed(math.nan) == "nan" and scrubbed(math.inf) == "inf" and scrubbed(1.5) == 1.5
        assert scrubbed(b"abc") == "[3 bytes]"
        assert scrubbed(None) is None and scrubbed(True) is True and scrubbed(3) == 3
        assert isinstance(scrubbed(MagicMock()), str)
        assert scrubbed(TranscriptLog).startswith("<class")

    def test_depth_and_length_are_bounded(self) -> None:
        deep: Any = "x"
        for _ in range(100):
            deep = [deep]
        assert "[too deep]" in json.dumps(scrubbed(deep))
        long = scrubbed("y" * (transcripts_mod.MAX_STRING_CHARS + 10))
        assert len(long) < transcripts_mod.MAX_STRING_CHARS + 40 and long.endswith("chars]")
        assert len(scrubbed(list(range(10_000)))) == 5_000

    def test_a_dataclass_type_is_not_read_as_an_instance(self) -> None:
        @dataclass
        class Point:
            x: int = 1

        assert scrubbed(Point()) == {"_type": "Point", "x": 1}
        assert isinstance(scrubbed(Point), str)


class TestLog:
    def test_one_private_file_per_session(self, tmp_path: Path) -> None:
        log = TranscriptLog(tmp_path / "t")
        first, second = log.start("review"), log.start("verify")
        assert first is not None and second is not None
        first.write("start", prompt=f"key {SECRET}")
        first.message(_assistant(TextBlock(text="ok")))
        first.close()
        second.close("SessionCapError")
        assert [p.name.split("-")[-2:] for p in log.files] == [["001", "review.jsonl"], ["002", "verify.jsonl"]]
        assert all(p.name.startswith("answerable-") for p in log.files)
        assert stat.S_IMODE(first.path.stat().st_mode) == 0o600
        assert stat.S_IMODE((tmp_path / "t").stat().st_mode) == 0o700
        lines = _lines(first.path)
        assert [line["type"] for line in lines] == ["start", "message", "end"]
        assert SECRET not in first.path.read_text()
        assert lines[1]["message"]["_type"] == "AssistantMessage"
        assert lines[2] == {"type": "end", "outcome": "done", "error": None}
        assert _lines(second.path) == [{"type": "end", "outcome": "error", "error": "SessionCapError"}]

    @pytest.mark.parametrize("label", ["../../x", "Review", "a/b", "", "x" * 40, "fix check"])
    def test_a_strange_label_becomes_session(self, tmp_path: Path, label: str) -> None:
        log = TranscriptLog(tmp_path)
        transcript = log.start(label)
        assert transcript is not None
        assert transcript.path.parent == tmp_path and transcript.path.name.endswith("-session.jsonl")
        transcript.close()

    def test_an_existing_file_is_never_written(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        log = TranscriptLog(tmp_path)
        (tmp_path / f"answerable-{log._run}-001-review.jsonl").symlink_to(tmp_path / "target")
        assert log.start("review") is None
        assert not (tmp_path / "target").exists()
        assert "Could not write a session transcript" in caplog.text
        assert log.start("review") is None  # no more after a failure

    def test_a_failed_write_stops_the_log_quietly(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        log = TranscriptLog(tmp_path)
        transcript = log.start("review")
        assert transcript is not None
        transcript._handle = MagicMock(write=MagicMock(side_effect=OSError(28, "No space left on device")))
        with caplog.at_level(logging.WARNING, logger="answerable"):
            transcript.write("start", prompt="p")
            transcript.message("m")
            transcript.close()
        assert caplog.text.count("Could not write a session transcript") == 1
        assert "No space left on device" in caplog.text
        assert log.start("verify") is None

    def test_a_lone_surrogate_breaks_nothing(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        # json.loads makes one of a "\\ud83d" escape, as in a tool result cut
        # inside an emoji; it is valid input, not a write error.
        log = TranscriptLog(tmp_path)
        transcript = log.start("review")
        assert transcript is not None
        transcript.message(json.loads('{"content": "cut: \\ud83d", "k\\udc80": "v"}'))
        transcript.close()
        assert "Could not write a session transcript" not in caplog.text
        lines = _lines(transcript.path)
        assert [line["type"] for line in lines] == ["message", "end"]
        assert lines[0]["message"] == {"content": "cut: \ufffd", "k\ufffd": "v"}
        later = log.start("verify")
        assert later is not None
        later.close()

    def test_a_file_stops_at_its_size_limit(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(transcripts_mod, "MAX_FILE_BYTES", 200)
        transcript = TranscriptLog(tmp_path).start("review")
        assert transcript is not None
        for _ in range(10):
            transcript.message("z" * 50)
        transcript.close()
        types = [line["type"] for line in _lines(transcript.path)]
        assert types[-2:] == ["truncated", "end"] and types.count("truncated") == 1
        assert types.count("message") == 2

    def test_the_run_stops_at_its_size_limit(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        size = len(json.dumps({"type": "message", "message": "z" * 50}, ensure_ascii=False)) + 1
        monkeypatch.setattr(transcripts_mod, "MAX_RUN_BYTES", 4 * size + 10)
        log = TranscriptLog(tmp_path)
        for label in ("review", "verify"):
            transcript = log.start(label)
            assert transcript is not None
            for _ in range(3):
                transcript.message("z" * 50)
            transcript.close()
        first, second = (_lines(p) for p in log.files)
        assert [line["type"] for line in first] == ["message", "message", "message", "end"]
        assert [line["type"] for line in second] == ["message", "truncated", "end"]


class TestQuery:
    @pytest.mark.asyncio
    async def test_every_message_is_written(self, tmp_path: Path) -> None:
        log = TranscriptLog(tmp_path)

        async def gen(**_: Any) -> Any:
            yield _assistant(TextBlock(text=f"read {SECRET}"), ToolUseBlock(id="1", name="Read", input={"f": "a"}))
            yield _result_msg()

        options = QueryOptions(model="m", max_turns=5, transcript=log, transcript_label="verify")
        with patch("answerable.sdk._query", side_effect=gen):
            result = await query(f"the prompt {SECRET}", options=options, system="the system")
        assert result.response == "done"
        (path,) = log.files
        assert path.name.endswith("-001-verify.jsonl")
        lines = _lines(path)
        assert [line["type"] for line in lines] == ["start", "message", "message", "end"]
        start = lines[0]
        assert {k: start[k] for k in ("kind", "attempt", "model", "max_turns", "system", "structured")} == {
            "kind": "verify", "attempt": 1, "model": "m", "max_turns": 5, "system": "the system",
            "structured": False,
        }
        assert start["prompt"].startswith("the prompt ")
        assert [line["message"]["_type"] for line in lines[1:3]] == ["AssistantMessage", "ResultMessage"]
        assert lines[3]["outcome"] == "done"
        assert SECRET not in path.read_text()

    @pytest.mark.asyncio
    async def test_each_attempt_has_its_own_file(self, tmp_path: Path) -> None:
        log = TranscriptLog(tmp_path)
        calls = 0

        async def gen(**_: Any) -> Any:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("Command failed with exit code 1")
            yield _result_msg()

        with patch("answerable.sdk._query", side_effect=gen), patch("asyncio.sleep", new_callable=AsyncMock):
            await query("p", options=QueryOptions(transcript=log, transcript_label="review"))
        first, second = (_lines(p) for p in log.files)
        assert (first[0]["attempt"], first[-1]) == (1, {"type": "end", "outcome": "error", "error": "RuntimeError"})
        assert (second[0]["attempt"], second[-1]["outcome"]) == (2, "done")

    @pytest.mark.asyncio
    async def test_a_disallowed_tool_is_recorded(self, tmp_path: Path) -> None:
        log = TranscriptLog(tmp_path)

        async def gen(**_: Any) -> Any:
            yield _assistant(ToolUseBlock(id="1", name="Bash", input={"command": "id"}))
            yield _result_msg()

        with patch("answerable.sdk._query", side_effect=gen), pytest.raises(DisallowedToolError):
            await query("p", options=QueryOptions(transcript=log))
        lines = _lines(log.files[0])
        assert lines[-1] == {"type": "end", "outcome": "error", "error": "DisallowedToolError"}
        assert lines[1]["message"]["content"][0]["name"] == "Bash"

    @pytest.mark.asyncio
    async def test_a_broken_log_never_fails_the_session(self, tmp_path: Path) -> None:
        target = tmp_path / "file"
        target.write_text("")
        log = TranscriptLog(target / "sub")  # its directory cannot be made

        async def gen(**_: Any) -> Any:
            yield _result_msg("fine")

        with patch("answerable.sdk._query", side_effect=gen):
            result = await query("p", options=QueryOptions(transcript=log))
        assert result.response == "fine" and log.files == []

    @pytest.mark.asyncio
    async def test_without_a_log_nothing_changes(self) -> None:
        async def gen(**_: Any) -> Any:
            yield _result_msg("fine")

        with patch("answerable.sdk._query", side_effect=gen):
            assert (await query("p")).response == "fine"


class TestSessionPlan:
    def test_the_plan_passes_the_log_and_the_kind(self, tmp_path: Path) -> None:
        log = TranscriptLog(tmp_path)
        plan = SessionPlan(transcripts=log)
        options = plan.options("fix-check", stats=RunStats())
        assert options.transcript is log and options.transcript_label == "fix-check"
        assert SessionPlan().options("review", stats=RunStats()).transcript is None
        assert plan == SessionPlan()  # the log is not part of the plan's identity
