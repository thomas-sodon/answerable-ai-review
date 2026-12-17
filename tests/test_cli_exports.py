"""The findings file, the SARIF file and the transcripts in a run (cli, rule S6)."""

from __future__ import annotations

import json
import logging
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from answerable import cli
from answerable.carry import CarriedForward
from answerable.github import GitHubError, PRMeta
from answerable.review import (
    DuplicateFinding,
    PostReviewResult,
    RefutedFinding,
    ReviewFinding,
    ReviewResult,
    RevisedFinding,
    SuppressedFinding,
    UnrepliedComments,
)
from answerable.sdk import RunStats
from answerable.transcripts import TranscriptLog

ARGV = ["answerable", "--repo", "owner/repo", "--pr", "1"]
SHA = "a" * 40
DIFF = "diff --git a/app/a.py b/app/a.py\n--- a/app/a.py\n+++ b/app/a.py\n@@ -1 +1,2 @@\n x\n+y\n"


def _f(title: str, **overrides: Any) -> ReviewFinding:
    values: dict[str, Any] = {
        "file": "app/a.py", "line": 2, "severity": "bug", "title": title,
        "description": f"about {title}", "fix_plan": "fix it",
    }
    values.update(overrides)
    return ReviewFinding(**values)


@dataclass
class Run:
    code: int
    record: dict[str, Any]
    outputs: dict[str, str]
    reviewer_cls: MagicMock
    out: str


@pytest.fixture
def out(tmp_path: Path) -> Path:
    path = tmp_path / "exports"
    path.mkdir()
    return path


def _main(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], *flags: str, result: ReviewResult | None = None,
    post: PostReviewResult | None = None, post_error: Exception | None = None,
    review_error: Exception | None = None, meta: PRMeta | None = None, env: dict[str, str] | None = None,
    tracked: list[ReviewFinding] | None = None, skipped: list[ReviewFinding] | None = None,
    partly: PostReviewResult | None = None,
) -> Run:
    record = tmp_path / "run.json"
    outputs = tmp_path / "outputs"
    outputs.write_text("")
    reviewer = MagicMock(stats=RunStats(), findings_seen=False, stage="review")
    reviewer.review = AsyncMock(return_value=result, side_effect=review_error)
    if post_error is not None:
        reviewer.post_review.side_effect = post_error
    if partly is not None:
        reviewer.partly_posted = partly
    reviewer.post_review.return_value = post or PostReviewResult(posted=[], reopened=[], filtered=[], skipped=[])
    reviewer.find_unreplied_comments.return_value = UnrepliedComments()
    reviewer._filter_tracked_findings.side_effect = lambda f, _pr=None: [x for x in f if x not in (tracked or [])]
    reviewer._categorize_by_thread_state.side_effect = lambda _pr, f: (
        [x for x in f if x not in (skipped or [])], [x for x in f if x in (skipped or [])], [],
    )
    host = MagicMock()
    host.get_pr_meta.return_value = meta or PRMeta(author_login="dev", base_ref="main")
    host.get_pr_commits.return_value = []
    with (
        patch.object(sys, "argv", [*ARGV, *flags, "--run-record", str(record)]),
        patch.dict("os.environ", {"GITHUB_ACTIONS": "true", "GITHUB_OUTPUT": str(outputs), **(env or {})}),
        patch("answerable.cli._load_toml_defaults", return_value={}),
        patch("answerable.cli._pr_host", return_value=host),
        patch("answerable.cli.PRReviewer", return_value=reviewer) as reviewer_cls,
    ):
        try:
            cli.main()
            code = 0
        except SystemExit as exc:
            code = int(exc.code or 0)
    lines = outputs.read_text().splitlines()
    return Run(
        code, json.loads(record.read_text()), dict(line.split("=", 1) for line in lines), reviewer_cls,
        capsys.readouterr().out,
    )


def _statuses(path: Path) -> list[tuple[str, str]]:
    return [(f["title"], f["status"]) for f in json.loads(path.read_text())["findings"]]


class TestReview:
    def test_both_files_say_what_became_of_each_finding(
        self, tmp_path: Path, out: Path, capsys: pytest.CaptureFixture[str],
    ) -> None:
        posted, existing, capped = _f("SECRET-posted"), _f("existing"), _f("capped")
        held, dup, refuted = _f("held"), _f("dup"), _f("refuted")
        result = ReviewResult(
            findings=[posted, existing, capped], summary="the summary", diff=DIFF, head_sha=SHA,
            suppressed=[SuppressedFinding(held, "min-severity")],
            duplicates=[DuplicateFinding(dup, "C3 by @bob", "same")],
            refuted=[RefutedFinding(refuted, "it is guarded")],
            revised=[RevisedFinding(_f("SECRET-posted", severity="nit"), posted, "worse than said")],
        )
        post = PostReviewResult(posted=[posted], reopened=[], filtered=[], skipped=[existing], capped=[capped])
        findings, sarif = out / "f.json", out / "s.sarif"
        run = _main(tmp_path, capsys, "--findings-file", str(findings), "--sarif-file", str(sarif),
                    result=result, post=post)
        assert run.code == 1
        assert _statuses(findings) == [
            ("SECRET-posted", "posted"), ("existing", "existing-thread"), ("capped", "capped"),
            ("held", "suppressed"), ("dup", "duplicate"), ("refuted", "refuted"),
        ]
        doc = json.loads(findings.read_text())
        assert (doc["mode"], doc["repo"], doc["pr"], doc["head_sha"], doc["result"]) == (
            "review", "owner/repo", 1, SHA, "failed-findings",
        )
        assert doc["summary"] == "the summary" and doc["revised"][0]["reason"] == "worse than said"
        log = json.loads(sarif.read_text())
        assert [r["properties"]["answerableStatus"] for r in log["runs"][0]["results"]] == [
            "posted", "existing-thread", "duplicate",
        ]
        assert run.outputs["findings-file-path"] == str(findings.resolve())
        assert run.outputs["sarif-file-path"] == str(sarif.resolve())
        assert run.record["exports"] == ["findings-file", "sarif-file"]
        # The run record still holds counts only.
        assert "SECRET" not in (tmp_path / "run.json").read_text()

    def test_findings_the_sarif_file_cannot_place_are_counted_in_the_summary(
        self, tmp_path: Path, out: Path, capsys: pytest.CaptureFixture[str],
    ) -> None:
        placed, elsewhere = _f("placed"), _f("elsewhere", file="docs/other.md")
        result = ReviewResult(findings=[placed, elsewhere], diff=DIFF, head_sha=SHA)
        post = PostReviewResult(posted=[placed, elsewhere], reopened=[], filtered=[], skipped=[])
        summary = tmp_path / "summary.md"
        run = _main(tmp_path, capsys, "--sarif-file", str(out / "s.sarif"), result=result, post=post,
                    env={"GITHUB_STEP_SUMMARY": str(summary)})
        assert run.code == 1
        log = json.loads((out / "s.sarif").read_text())
        assert [r["message"]["text"].split("\n")[0] for r in log["runs"][0]["results"]] == ["placed"]
        assert log["runs"][0]["properties"] == {"findingsWithoutLocation": 1}
        assert "| Findings outside the diff left out of the SARIF file | 1 |" in summary.read_text()

    def test_nothing_is_written_by_default(self, tmp_path: Path, out: Path,
                                           capsys: pytest.CaptureFixture[str]) -> None:
        run = _main(tmp_path, capsys, result=ReviewResult(findings=[], diff=DIFF))
        assert run.code == 0
        assert list(out.iterdir()) == []
        assert (run.outputs["findings-file-path"], run.outputs["sarif-file-path"]) == ("", "")
        assert run.record["exports"] == [] and run.record["transcript_files"] == 0
        assert run.reviewer_cls.call_args.kwargs["transcripts"] is None

    def test_the_environment_sets_them(self, tmp_path: Path, out: Path,
                                       capsys: pytest.CaptureFixture[str]) -> None:
        run = _main(tmp_path, capsys, result=ReviewResult(findings=[], diff=DIFF),
                    env={"ANSWERABLE_FINDINGS_FILE": str(out / "f.json")})
        assert run.code == 0 and json.loads((out / "f.json").read_text())["findings"] == []

    def test_a_failed_post_leaves_the_findings_unposted(
        self, tmp_path: Path, out: Path, capsys: pytest.CaptureFixture[str],
    ) -> None:
        result = ReviewResult(findings=[_f("a")], diff=DIFF)
        run = _main(tmp_path, capsys, "--findings-file", str(out / "f.json"), result=result,
                    post_error=GitHubError("boom"))
        assert run.code == 1
        assert _statuses(out / "f.json") == [("a", "unposted")]
        assert json.loads((out / "f.json").read_text())["result"] == "failed-error"

    def test_a_post_that_failed_part_way_records_what_went_out(
        self, tmp_path: Path, out: Path, capsys: pytest.CaptureFixture[str],
    ) -> None:
        posted, reopened, rest = _f("posted"), _f("reopened"), _f("rest")
        result = ReviewResult(findings=[posted, reopened, rest], diff=DIFF)
        partly = PostReviewResult(posted=[posted], reopened=[reopened], filtered=[], skipped=[])
        run = _main(tmp_path, capsys, "--findings-file", str(out / "f.json"), result=result,
                    post_error=GitHubError("HTTP 502", status=502), partly=partly)
        assert (run.code, run.record["result"], run.record["posted"]) == (1, "failed-error", 2)
        assert run.outputs["posted-count"] == "2"
        assert _statuses(out / "f.json") == [("posted", "posted"), ("reopened", "reopened"), ("rest", "unposted")]

    def test_a_post_that_failed_after_escalating_records_the_escalation(
        self, tmp_path: Path, out: Path, capsys: pytest.CaptureFixture[str],
    ) -> None:
        escalated, tracked, existing, rest = _f("escalated"), _f("tracked"), _f("existing"), _f("rest")
        result = ReviewResult(findings=[escalated, tracked, existing, rest], diff=DIFF)
        partly = PostReviewResult(posted=[], reopened=[], filtered=[tracked], skipped=[existing],
                                  disputed=[escalated])
        run = _main(tmp_path, capsys, "--findings-file", str(out / "f.json"), result=result,
                    post_error=GitHubError("HTTP 502", status=502), partly=partly)
        # Nothing was posted: an escalation files an issue, and posts no finding.
        assert (run.code, run.record["result"], run.record["posted"]) == (1, "failed-error", None)
        assert _statuses(out / "f.json") == [
            ("escalated", "escalated"), ("tracked", "tracked"), ("existing", "existing-thread"),
            ("rest", "unposted"),
        ]

    def test_a_failed_review_writes_nothing(self, tmp_path: Path, out: Path,
                                            capsys: pytest.CaptureFixture[str],
                                            caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.INFO):
            run = _main(tmp_path, capsys, "--findings-file", str(out / "f.json"),
                        review_error=RuntimeError("no"))
        assert run.code == 1 and list(out.iterdir()) == []
        assert "No findings file or SARIF file was written" in caplog.text

    def test_a_skipped_review_writes_nothing(self, tmp_path: Path, out: Path,
                                             capsys: pytest.CaptureFixture[str]) -> None:
        run = _main(tmp_path, capsys, "--skip-drafts", "--sarif-file", str(out / "s.sarif"),
                    meta=PRMeta(is_draft=True))
        assert (run.code, run.record["result"]) == (0, "skipped")
        assert list(out.iterdir()) == [] and run.outputs["sarif-file-path"] == ""

    def test_a_carried_forward_verdict_writes_nothing(self, tmp_path: Path, out: Path,
                                                      capsys: pytest.CaptureFixture[str]) -> None:
        result = ReviewResult(diff=DIFF, carried_forward=CarriedForward(review_id=7, commit=SHA))
        run = _main(tmp_path, capsys, "--findings-file", str(out / "f.json"), result=result)
        assert (run.code, run.record["result"]) == (0, "carried-forward")
        assert list(out.iterdir()) == []

    def test_a_dry_run_says_what_a_real_run_would_do(
        self, tmp_path: Path, out: Path, capsys: pytest.CaptureFixture[str],
    ) -> None:
        new, tracked, existing = _f("new"), _f("tracked"), _f("existing")
        result = ReviewResult(findings=[new, tracked, existing], diff=DIFF)
        run = _main(tmp_path, capsys, "--dry-run", "--findings-file", str(out / "f.json"),
                    "--max-findings", "1", result=result, tracked=[tracked], skipped=[existing])
        assert run.code == 1
        assert _statuses(out / "f.json") == [("new", "posted"), ("tracked", "tracked"), ("existing", "existing-thread")]
        assert json.loads((out / "f.json").read_text())["mode"] == "dry-run"


class TestPaths:
    def test_a_path_in_the_working_directory_stops_the_run(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    ) -> None:
        inside = cli._session_root() / "findings.json"
        run = _main(tmp_path, capsys, "--findings-file", str(inside), result=ReviewResult(diff=DIFF))
        assert (run.code, run.record["failure_reason"]) == (1, "export_path")
        run.reviewer_cls.assert_not_called()
        assert "::error title=Answerable::findings-file leads into the working directory" in run.out
        assert not inside.exists()

    def test_a_symlink_into_the_working_directory_stops_the_run(
        self, tmp_path: Path, out: Path, capsys: pytest.CaptureFixture[str],
    ) -> None:
        (out / "link").symlink_to(cli._session_root())
        run = _main(tmp_path, capsys, "--debug-transcript-dir", str(out / "link" / "t"),
                    result=ReviewResult(diff=DIFF))
        assert (run.code, run.record["failure_reason"]) == (1, "export_path")
        run.reviewer_cls.assert_not_called()

    def test_a_context_path_counts_even_when_a_fork_does_not_get_it(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    ) -> None:
        shared = tmp_path / "shared"
        shared.mkdir()
        run = _main(tmp_path, capsys, "--context-paths", str(shared), "--sarif-file", str(shared / "s.sarif"),
                    result=ReviewResult(diff=DIFF), meta=PRMeta(is_cross_repository=True))
        assert (run.code, run.record["failure_reason"]) == (1, "export_path")
        assert not (shared / "s.sarif").exists()

    def test_the_run_record_is_not_overwritten(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        run = _main(tmp_path, capsys, "--findings-file", str(tmp_path / "run.json"),
                    result=ReviewResult(diff=DIFF))
        assert (run.code, run.record["failure_reason"]) == (1, "export_path")

    @pytest.mark.parametrize("value", ["findings.json", "./x", "~/x"])
    def test_a_relative_path_is_a_usage_error(self, tmp_path: Path, value: str,
                                              capsys: pytest.CaptureFixture[str]) -> None:
        with patch.object(sys, "argv", [*ARGV, "--findings-file", value]), pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 2
        assert "not an absolute path" in capsys.readouterr().err

    def test_the_replies_audit_ignores_them(self, tmp_path: Path, out: Path,
                                            capsys: pytest.CaptureFixture[str],
                                            caplog: pytest.LogCaptureFixture) -> None:
        inside = cli._session_root() / "f.json"
        with caplog.at_level(logging.INFO):
            run = _main(tmp_path, capsys, "--mode", "replies", "--findings-file", str(inside))
        assert run.code == 0 and not inside.exists()
        assert "findings-file ignored: mode replies starts no review" in caplog.text


class TestTranscripts:
    def test_the_log_reaches_the_reviewer_with_a_warning(
        self, tmp_path: Path, out: Path, capsys: pytest.CaptureFixture[str],
    ) -> None:
        run = _main(tmp_path, capsys, "--debug-transcript-dir", str(out / "t"),
                    result=ReviewResult(findings=[], diff=DIFF))
        assert run.code == 0
        log = run.reviewer_cls.call_args.kwargs["transcripts"]
        assert isinstance(log, TranscriptLog) and log.directory == (out / "t").resolve()
        assert run.out.count("::warning title=Answerable::debug-transcript-dir is set") == 1
        assert "do not upload the files" in run.out
        assert run.record["transcript_files"] == 0
