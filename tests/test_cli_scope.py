"""The CLI's skip rules, .gitattributes read and coverage notes (reviewer and hosts mocked)."""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from answerable import cli
from answerable.github import BranchHead, CommitRecord, GitHubError, PRMeta
from answerable.identity import Actor
from answerable.review import PostReviewResult, UnrepliedComments
from answerable.scope import Coverage
from answerable.sdk import RunStats

BASE_ARGV = ["answerable", "--repo", "owner/repo", "--pr", "1"]
SHA = "1234567890abcdef1234567890abcdef12345678"
DEPENDABOT = Actor("dependabot[bot]", True)


@dataclass
class FakeResult:
    summary: str = "s"
    findings: list[object] = field(default_factory=list)
    diff: str | None = None
    refuted: list[object] = field(default_factory=list)
    revised: list[object] = field(default_factory=list)
    duplicates: list[object] = field(default_factory=list)
    persisting: list[object] = field(default_factory=list)
    fixed: list[object] = field(default_factory=list)
    unusable: list[str] = field(default_factory=list)
    incomplete: list[str] = field(default_factory=list)
    coverage: object = None


@dataclass
class FakeBranchHost:
    """The default branch: one commit, and the files on it."""

    files: dict[str, str] = field(default_factory=dict)
    error: GitHubError | None = None
    reads: list[tuple[str, str]] = field(default_factory=list)

    def get_default_branch_sha(self) -> BranchHead:
        return BranchHead(name="main", sha=SHA)

    def get_file_text(self, path: str, sha: str, *, max_bytes: int = 0) -> str | None:
        self.reads.append((path, sha))
        if self.error is not None and path == ".gitattributes":
            raise self.error
        return self.files.get(path)


@dataclass
class Run:
    code: int
    record: dict[str, Any]
    reviewer_cls: MagicMock
    reviewer: MagicMock
    pr_host: MagicMock
    out: str
    outputs: str


def _pr_host(meta: PRMeta | None = None, commits: list[CommitRecord] | None = None) -> MagicMock:
    host = MagicMock()
    host.get_pr_meta.return_value = meta or PRMeta(author_login="pr-author", base_ref="main")
    host.get_pr_commits.return_value = commits or []
    return host


def _main(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    *argv: str,
    result: FakeResult | None = None,
    pr_host: MagicMock | None = None,
    branch: FakeBranchHost | None = None,
) -> Run:
    path = tmp_path / "run.json"
    outputs = tmp_path / "outputs"
    outputs.write_text("")
    reviewer = MagicMock(stats=RunStats())
    reviewer.review = AsyncMock(return_value=result or FakeResult())
    reviewer.post_review.return_value = PostReviewResult(posted=[], reopened=[], filtered=[], skipped=[])
    reviewer.find_unreplied_comments.return_value = UnrepliedComments()
    host = pr_host or _pr_host()
    with (
        patch.object(sys, "argv", [*BASE_ARGV, "--run-record", str(path), *argv]),
        patch.dict("os.environ", {"GITHUB_ACTIONS": "true", "GITHUB_OUTPUT": str(outputs)}),
        patch("answerable.cli._load_review_defaults", return_value={}),
        patch("answerable.cli._config_host", return_value=branch or FakeBranchHost()),
        patch("answerable.cli._pr_host", return_value=host),
        patch("answerable.cli.PRReviewer", return_value=reviewer) as reviewer_cls,
    ):
        try:
            cli.main()
            code = 0
        except SystemExit as exc:
            code = int(exc.code or 0)
    out = capsys.readouterr().out
    return Run(code, json.loads(path.read_text()), reviewer_cls, reviewer, host, out, outputs.read_text())


class TestSkip:
    def test_a_draft_is_skipped_without_a_review(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        run = _main(tmp_path, capsys, "--skip-drafts", pr_host=_pr_host(PRMeta(is_draft=True)))
        assert run.code == 0
        assert (run.record["result"], run.record["skipped_reason"]) == ("skipped", "draft")
        assert (run.record["posted"], run.record["blocking"], run.record["sessions"]) == (0, 0, 0)
        run.reviewer_cls.assert_not_called()
        assert run.out.count("::warning title=Answerable::The review was skipped") == 1
        assert "ready_for_review" in run.out
        assert "skipped-reason=draft\n" in run.outputs and "result=skipped\n" in run.outputs

    def test_a_dry_run_is_skipped_too(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        run = _main(tmp_path, capsys, "--dry-run", "--skip-labels", "wip",
                    pr_host=_pr_host(PRMeta(labels=("WIP",))))
        assert (run.code, run.record["result"], run.record["mode"]) == (0, "skipped", "dry-run")
        run.reviewer_cls.assert_not_called()

    def test_no_rule_holds(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        run = _main(tmp_path, capsys, "--skip-drafts")
        assert (run.code, run.record["result"], run.record["skipped_reason"]) == (0, "passed", None)
        run.reviewer.review.assert_awaited_once()
        run.pr_host.get_pr_commits.assert_not_called()

    def test_no_rule_set_reads_nothing(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        run = _main(tmp_path, capsys)
        run.pr_host.get_pr_meta.assert_not_called()
        run.reviewer.review.assert_awaited_once()

    def test_replies_mode_is_never_skipped(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        run = _main(tmp_path, capsys, "--mode", "replies", "--skip-drafts",
                    pr_host=_pr_host(PRMeta(is_draft=True)))
        assert run.record["result"] == "passed" and run.record["skipped_reason"] is None
        run.pr_host.get_pr_meta.assert_not_called()
        run.reviewer.find_unreplied_comments.assert_called_once()

    def test_an_unreadable_pull_request_is_reviewed(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        host = _pr_host()
        host.get_pr_meta.side_effect = GitHubError("HTTP 502")
        run = _main(tmp_path, capsys, "--skip-drafts", pr_host=host)
        assert run.record["result"] == "passed"
        run.reviewer.review.assert_awaited_once()

    def test_authors(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        meta = PRMeta(author_login="app/dependabot", author_is_bot=True)
        commits = [CommitRecord("a" * 40, DEPENDABOT, Actor("web-flow", False), True)]
        run = _main(tmp_path, capsys, "--skip-authors", "dependabot[bot],web-flow",
                    pr_host=_pr_host(meta, commits))
        assert (run.code, run.record["skipped_reason"]) == (0, "author")

    def test_unreadable_commits_are_reviewed(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        host = _pr_host(PRMeta(author_login="app/dependabot", author_is_bot=True))
        host.get_pr_commits.side_effect = GitHubError("PR #1 has 250 or more commits")
        run = _main(tmp_path, capsys, "--skip-authors", "dependabot[bot]", pr_host=host)
        assert run.record["result"] == "passed"
        run.reviewer.review.assert_awaited_once()

    def test_a_skip_needs_no_credential(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        run = _main(tmp_path, capsys, "--missing-anthropic-credential", "--skip-drafts",
                    pr_host=_pr_host(PRMeta(is_draft=True)))
        assert (run.code, run.record["result"]) == (0, "skipped")

    def test_without_a_skip_a_missing_credential_fails_first(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    ) -> None:
        run = _main(tmp_path, capsys, "--missing-anthropic-credential", "--skip-drafts")
        assert (run.code, run.record["result"], run.record["failure_reason"]) == (1, "failed-error", "setup")
        run.reviewer_cls.assert_not_called()
        assert "::error title=Answerable::mode 'review' needs anthropic-api-key" in run.out

    def test_replies_mode_needs_no_credential(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        run = _main(tmp_path, capsys, "--mode", "replies", "--missing-anthropic-credential")
        assert run.code == 0

    def test_the_flag_is_hidden(self, capsys: pytest.CaptureFixture[str]) -> None:
        with patch.object(sys, "argv", ["answerable", "--help"]), pytest.raises(SystemExit):
            cli.main()
        assert "missing-anthropic-credential" not in capsys.readouterr().out


class TestGitattributes:
    def test_read_at_the_settings_commit(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        branch = FakeBranchHost(files={
            "answerable.toml": '[review]\ngitattributes_filter = "generated"\n',
            ".gitattributes": "gen/** linguist-generated\n",
        })
        run = _main(tmp_path, capsys, "--config-source", "default-branch", branch=branch)
        attributes = run.reviewer_cls.call_args.kwargs["gitattributes"]
        assert attributes is not None and attributes.is_set("gen/a.ts")
        assert (".gitattributes", SHA) in branch.reads

    def test_not_read_when_off(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        branch = FakeBranchHost(files={".gitattributes": "* linguist-generated\n"})
        run = _main(tmp_path, capsys, branch=branch)
        assert run.reviewer_cls.call_args.kwargs["gitattributes"] is None
        assert branch.reads == []

    def test_absent(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        run = _main(tmp_path, capsys, "--gitattributes-filter", "generated")
        assert run.reviewer_cls.call_args.kwargs["gitattributes"] is None
        assert "::warning" not in run.out

    def test_unreadable_leaves_nothing_out(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        branch = FakeBranchHost(error=GitHubError("HTTP 500"))
        run = _main(tmp_path, capsys, "--gitattributes-filter", "generated", branch=branch)
        assert run.code == 0
        assert run.reviewer_cls.call_args.kwargs["gitattributes"] is None
        assert "::warning title=Answerable::Could not read .gitattributes" in run.out

    def test_not_read_in_replies_mode(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        branch = FakeBranchHost(files={".gitattributes": "* linguist-generated\n"})
        _main(tmp_path, capsys, "--mode", "replies", "--gitattributes-filter", "generated", branch=branch)
        assert branch.reads == []


class TestCoverage:
    def test_recorded_and_warned(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        coverage = Coverage(
            files=5, excluded=[("yarn.lock", "lockfile")], omitted=[("big.py", "size")],
            unlisted=1, truncated=["half.py"],
        )
        run = _main(tmp_path, capsys, result=FakeResult(coverage=coverage))
        assert run.code == 0
        record = run.record
        assert (record["omitted_files"], record["excluded_files"], record["truncated_files"]) == (2, 1, 1)
        assert record["not_reviewed"] == {"lockfile": 1, "size": 1, "api-limit": 1}
        assert record["coverage_complete"] is False
        assert "big.py" not in json.dumps(record)
        assert "omitted-files-count=2\n" in run.outputs
        assert run.out.count("::warning title=Answerable::The review did not read every changed file") == 1
        assert run.reviewer.post_review.call_args.kwargs["coverage"] is coverage

    def test_the_warning_names_the_remedy_that_applies(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    ) -> None:
        run = _main(tmp_path, capsys, result=FakeResult(coverage=Coverage(files=1, unlisted=1)))
        assert "GitHub gave no diff for some files" in run.out and "max-diff-chars" not in run.out
        run = _main(tmp_path, capsys, result=FakeResult(coverage=Coverage(files=1, truncated=["a.py"])))
        assert "max-diff-chars" in run.out and "GitHub gave no diff" not in run.out

    def test_complete_coverage_does_not_warn(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        coverage = Coverage(files=2, excluded=[("yarn.lock", "lockfile")])
        run = _main(tmp_path, capsys, result=FakeResult(coverage=coverage))
        assert run.record["coverage_complete"] is True and run.record["omitted_files"] == 0
        assert "::warning" not in run.out

    def test_include_paths_dropping_most_files_warns(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    ) -> None:
        excluded = [(f"f{i}.py", "include-paths") for i in range(3)]
        run = _main(tmp_path, capsys, result=FakeResult(coverage=Coverage(files=5, excluded=excluded)))
        assert "::warning title=Answerable::include-paths left out 3 of 5 changed files" in run.out
        excluded = [(f"f{i}.py", "include-paths") for i in range(2)]
        run = _main(tmp_path, capsys, result=FakeResult(coverage=Coverage(files=4, excluded=excluded)))
        assert "include-paths left out" not in run.out

    def test_a_result_without_coverage(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        run = _main(tmp_path, capsys, result=FakeResult(coverage=MagicMock()))
        assert run.record["omitted_files"] is None and run.record["coverage_complete"] is None

    def test_dry_run_prints_it(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        coverage = Coverage(files=3, omitted=[("big.py", "size")], truncated=["half.py"])
        run = _main(tmp_path, capsys, "--dry-run", result=FakeResult(coverage=coverage))
        assert "Not reviewed: 1 file(s) (over the size limits: 1)" in run.out
        assert "  [size] big.py" in run.out and "  [truncated] half.py" in run.out
