"""RunReport: run record, action outputs, job summary and annotations."""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from answerable.config import ConfigLoad
from answerable.gate import Result
from answerable.report import (
    SUMMARY_MAX_BYTES,
    ReportItem,
    RunReport,
    fit_summary,
    md_code,
    md_plain,
)
from answerable.sdk import RunStats

HOSTILE = (
    "![x](https://evil.example/p.png) <img src=x onerror=1> <!-- answerable:review --> "
    "@octocat [link](http://evil.example) www.evil.example\n## Forged heading\n::error::forged"
)


def _strip_code_spans(text: str) -> str:
    """*text* with every code span removed (fences of equal length)."""
    return re.sub(r"(?<!`)(`+)(?!`)(.*?)(?<!`)\1(?!`)", "", text)


def _report(**kwargs: object) -> RunReport:
    report = RunReport(repo="owner/repo", pr=7, version="9.9.9", started=1_700_000_000.0, **kwargs)  # type: ignore[arg-type]
    return report


class TestMarkdown:
    def test_code_span_holds_anything_on_one_line(self) -> None:
        span = md_code(HOSTILE, 1000)
        assert "\n" not in span
        assert _strip_code_spans(span) == ""
        assert span.startswith("`") and span.endswith("`")

    def test_backticks_inside_get_a_longer_fence(self) -> None:
        assert md_code("a `b` c") == "``a `b` c``"
        assert md_code("``x``") == "``` ``x`` ```"
        assert md_code("") == "` `"

    def test_invisible_and_control_characters_go(self) -> None:
        assert md_code("a\u200bb\u202ec\x00d\te") == "`a b c d e`"

    def test_clipped(self) -> None:
        assert md_code("x" * 300, 10) == "`xxxxxxx...`"

    def test_plain_text_escapes_markup(self) -> None:
        text = md_plain("a *b* [c](d) <e> @f\ng")
        assert text == "a \\*b\\* \\[c\\]\\(d\\) \\<e\\> \\@f g"


class TestOutputs:
    def test_every_output_is_one_line(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        out = tmp_path / "out"
        monkeypatch.setenv("GITHUB_OUTPUT", str(out))
        report = _report(stats=RunStats(sessions=2, cost_usd=0.123456), run_record_path="/tmp/r\nx.json")
        report.findings, report.posted, report.blocking = 3, 2, 2
        report.result = Result.FAILED_FINDINGS
        report.finish(1)
        report.write_outputs()
        lines = out.read_text().splitlines()
        assert dict(line.split("=", 1) for line in lines) == {
            "outcome": "failed", "result": "failed-findings", "findings-count": "3",
            "posted-count": "2", "blocking-count": "2", "unanswered-count": "",
            "omitted-files-count": "", "cost-usd": "0.1235", "reviewed-sha": "",
            "run-record-path": "/tmp/r x.json", "skipped-reason": "",
            "findings-file-path": "", "sarif-file-path": "",
        }

    def test_nothing_written_without_the_variable(self, tmp_path: Path) -> None:
        _report().write_outputs()  # no error, nothing to write to

    def test_write_failure_is_logged(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                     caplog: pytest.LogCaptureFixture) -> None:
        monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path))  # a directory
        _report().write_outputs()
        assert "Could not write the action outputs" in caplog.text

    def test_mock_stats_are_ignored(self) -> None:
        report = _report(stats=MagicMock())
        report.finish(None)
        assert report.outputs()["cost-usd"] == ""
        assert report.record()["sessions"] == 0


class TestFinish:
    @pytest.mark.parametrize(("code", "outcome", "result"), [
        (None, "passed", Result.PASSED),
        (0, "passed", Result.PASSED),
        (1, "failed", Result.FAILED_ERROR),
        (2, "failed", Result.FAILED_ERROR),
        ("boom", "failed", Result.FAILED_ERROR),
    ])
    def test_outcome_follows_the_exit_code(self, code: object, outcome: str, result: Result) -> None:
        report = _report()
        report.finish(code)
        assert (report.outcome, report.result) == (outcome, result)

    def test_a_decided_result_is_kept(self) -> None:
        report = _report()
        report.result = Result.FAILED_UNANSWERED
        report.finish(1)
        assert report.result is Result.FAILED_UNANSWERED


class TestRecord:
    def test_counts_names_and_fixed_words_only(self, tmp_path: Path) -> None:
        report = _report(stats=RunStats(sessions=1, tool_counts=Counter(Read=2), cost_usd=0.5))
        report.config = ConfigLoad(source="default-branch", path="answerable.toml", branch="main", sha="a" * 40, found=True)
        report.posted_items = [ReportItem("bug", "secret.py:1", "SECRET title")]
        report.failure_reason = "findings"
        report.result = Result.FAILED_FINDINGS
        report.finish(1)
        path = tmp_path / "sub" / "run.json"
        report.write_run_record(str(path))
        record = json.loads(path.read_text())
        assert record["result"] == "failed-findings"
        assert record["outcome"] == "failed"
        assert record["config_source"] == "default-branch"
        assert "SECRET" not in path.read_text()
        assert "secret" not in path.read_text()

    @pytest.mark.parametrize(("load", "expected"), [
        (ConfigLoad(), "none"),
        (ConfigLoad(source="default-branch", found=False), "none"),
        (ConfigLoad(source="default-branch", found=True, parse_error="line 2"), "none"),
        (ConfigLoad(source="local", path="x.toml", found=True), "local"),
    ])
    def test_config_source(self, load: ConfigLoad, expected: str) -> None:
        report = _report(config=load)
        assert report.record()["config_source"] == expected


class TestSummary:
    def test_hostile_text_only_inside_code_spans(self) -> None:
        report = _report()
        report.posted_items = [ReportItem(HOSTILE, HOSTILE, HOSTILE)]
        report.unanswered_items = [ReportItem("inline", "a.py:\n## x", HOSTILE)]
        report.failure_reason = HOSTILE
        report.result = Result.FAILED_ERROR
        report.config = ConfigLoad(source="default-branch", path=HOSTILE, branch=HOSTILE, sha="b" * 40, found=True)
        report.finish(1)
        text = report.summary_markdown()
        outside = _strip_code_spans(text)
        for bad in ("![", "<img", "<!--", "@octocat", "](", "http", "www.", "Forged heading", "::error"):
            assert bad not in outside, bad
        assert "\n## Forged" not in text

    def test_cleaned_titles_are_decoded_for_the_summary(self) -> None:
        finding = MagicMock(severity="bug", file="a.py", line=3, title="a &lt; b &lt;!-- x")
        item = ReportItem.of_finding(finding)
        assert item.title == "a < b <!-- x"
        report = _report()
        report.posted_items = [item]
        report.finish(1)
        text = report.summary_markdown()
        assert "<!--" not in _strip_code_spans(text)

    def test_lists_are_clipped(self) -> None:
        report = _report()
        report.posted_items = [ReportItem("nit", f"a.py:{i}", "t") for i in range(60)]
        report.finish(1)
        text = report.summary_markdown(limit=5)
        assert text.count("`a.py:") == 5
        assert "and 55 more" in text

    def test_dry_run_and_config_lines(self) -> None:
        report = _report(mode="dry-run", config=ConfigLoad(source="default-branch", path="answerable.toml",
                                                          branch="main", sha="c" * 40, found=False))
        report.result = Result.FAILED_FINDINGS
        report.finish(1)
        text = report.summary_markdown()
        assert "failed: findings would be posted" in text
        assert "Settings file: `answerable.toml` on the default branch `main` at `cccccccccccc` (not found" in text

    def test_fit_shortens_lists_then_cuts(self) -> None:
        report = _report()
        report.posted_items = [ReportItem("bug", "a.py:1", "x" * 150) for _ in range(60)]
        report.finish(1)
        full = report.summary_markdown()
        fitted = fit_summary(report.summary_markdown, len(full.encode()) - 1)
        assert len(fitted.encode()) < len(full.encode())
        assert "and 40 more" in fitted
        cut = fit_summary(lambda limit: "line\n" * 1000, 100)
        assert len(cut.encode()) <= 100
        assert cut.endswith("(clipped)\n")
        assert SUMMARY_MAX_BYTES < 1024 * 1024

    def test_written_once_when_enabled(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        summary = tmp_path / "summary.md"
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
        report = _report()
        report.finish(0)
        report.write_job_summary()
        assert summary.read_text().startswith("## Answerable review: passed")
        report.job_summary = False
        report.write_job_summary()
        assert summary.read_text().count("## Answerable") == 1

    def test_write_failure_is_logged(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                     caplog: pytest.LogCaptureFixture) -> None:
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path))
        report = _report()
        report.finish(0)
        report.write_job_summary()
        assert "Could not write the job summary" in caplog.text


class TestAnnotate:
    def test_once_per_category_and_escaped(self, monkeypatch: pytest.MonkeyPatch,
                                           capsys: pytest.CaptureFixture[str]) -> None:
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        report = _report()
        assert report.annotate("warning", "settings", "first 100%\n::error::forged") is True
        assert report.annotate("warning", "settings", "second") is False
        assert report.annotate("notice", "other", "third") is True
        out = capsys.readouterr().out.splitlines()
        assert out == [
            "::warning title=Answerable::first 100%25%0A::error::forged",
            "::notice title=Answerable::third",
        ]
        assert len(report.notes) == 2
        assert "::error" not in _strip_code_spans(report.notes[0]).replace("\\:", "")

    def test_only_printed_under_actions(self, capsys: pytest.CaptureFixture[str]) -> None:
        report = _report()
        report.annotate("error", "x", "message", note="custom")
        assert capsys.readouterr().out == ""
        assert report.notes == ["custom"]


class TestSessionsInTheReport:
    def _stats(self) -> RunStats:
        return RunStats(
            sessions=4, cost_usd=1.0, caps=Counter(turns=1, budget=1),
            models=Counter({"main-model": 3, "spare-model": 1}), fallback_sessions=1,
        )

    def test_record(self) -> None:
        report = _report(stats=self._stats(), provider="vertex")
        report.incomplete = ["verification"]
        report.finish(0)
        record = report.record()
        assert record["provider"] == "vertex"
        assert record["models"] == ["main-model", "spare-model"]
        assert (record["fallback_sessions"], record["session_caps"]) == (1, {"turns": 1, "budget": 1})
        assert record["incomplete_passes"] == ["verification"]
        assert isinstance(record["sdk_version"], str)

    def test_summary(self) -> None:
        report = _report(stats=self._stats())
        report.finish(0)
        text = report.summary_markdown()
        assert "| Sessions served by another model | 1 |" in text
        assert "| Sessions stopped at a cap | 2 |" in text
        assert "Models: `main-model`, `spare-model`." in text

    def test_sessions_without_a_reported_cost(self) -> None:
        report = _report(stats=RunStats(sessions=2, cost_usd=0.9, unreported_cost_sessions=1))
        report.finish(0)
        assert "| Sessions stopped before reporting their cost | 1 |" in report.summary_markdown()

    def test_quiet_without_caps_or_models(self) -> None:
        report = _report(stats=RunStats(sessions=1))
        report.finish(0)
        text = report.summary_markdown()
        assert "another model" not in text and "at a cap" not in text and "Models:" not in text
        assert "reporting their cost" not in text

    def test_a_hostile_model_name_stays_in_a_code_span(self) -> None:
        report = _report(stats=RunStats(sessions=1, models=Counter({HOSTILE: 1})))
        report.finish(0)
        outside = _strip_code_spans(report.summary_markdown())
        for bad in ("![", "<img", "@octocat", "](", "http", "::error"):
            assert bad not in outside, bad
