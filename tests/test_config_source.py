"""Settings sources: the default branch's answerable.toml, local files, --mode,
and what the CLI reports about them."""

from __future__ import annotations

import json
import logging
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from answerable import cli
from answerable.config import (
    MAX_CONFIG_BYTES,
    ConfigLoad,
    changed_trusted_files,
    diff_paths,
    load_default_branch_config,
)
from answerable.github import BranchHead, GitHubError
from answerable.review import PostReviewResult, UnrepliedComments

SHA = "1234567890abcdef1234567890abcdef12345678"
BASE_ARGV = ["answerable", "--repo", "owner/repo", "--pr", "1"]
DEFAULT_BRANCH = [*BASE_ARGV, "--config-source", "default-branch"]


@dataclass
class FakeConfigHost:
    """Answers the two default-branch reads; records what was asked."""

    text: str | None = None
    branch_error: Exception | None = None
    file_error: Exception | None = None
    calls: list[tuple[str, ...]] = field(default_factory=list)

    def get_default_branch_sha(self) -> BranchHead:
        self.calls.append(("branch",))
        if self.branch_error:
            raise self.branch_error
        return BranchHead(name="main", sha=SHA)

    def get_file_text(self, path: str, sha: str, *, max_bytes: int = 0) -> str | None:
        self.calls.append(("file", path, sha, str(max_bytes)))
        if self.file_error:
            raise self.file_error
        return self.text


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
    listed_paths: frozenset[str] = frozenset()


@dataclass
class FakeFinding:
    severity: str = "bug"
    file: str = "a.py"
    line: int = 3
    title: str = "Off by one"
    description: str = "d"


def _main(argv: list[str], host: FakeConfigHost | None = None, result: FakeResult | None = None,
          posted: list[object] | None = None, unreplied: UnrepliedComments | None = None) -> tuple[int, MagicMock]:
    """Run main() with the reviewer mocked; return (exit code, PRReviewer mock)."""
    with (
        patch.object(sys, "argv", argv),
        patch("answerable.cli._config_host", return_value=host or FakeConfigHost()),
        patch("answerable.cli.PRReviewer") as mock_cls,
        patch("answerable.cli.asyncio") as mock_asyncio,
    ):
        mock_asyncio.run.return_value = result or FakeResult()
        reviewer = mock_cls.return_value
        reviewer.post_review.return_value = PostReviewResult(
            posted=posted or [], reopened=[], filtered=[], skipped=[],  # type: ignore[arg-type]
        )
        reviewer.find_unreplied_comments.return_value = unreplied or UnrepliedComments()
        reviewer._filter_tracked_findings.side_effect = lambda found, _pr=None: found
        reviewer._categorize_by_thread_state.side_effect = lambda _pr, found: (found, [], [])
        try:
            cli.main()
        except SystemExit as exc:
            return int(exc.code or 0), mock_cls
        return 0, mock_cls


class TestLoadDefaultBranchConfig:
    def test_reads_the_file_at_the_resolved_commit(self) -> None:
        host = FakeConfigHost(text="[review]\nmax_files = 7\nverify_findings = false\n")
        load = ConfigLoad()
        assert load_default_branch_config(host, "answerable.toml", load) == {
            "max_files": 7, "verify_findings": False,
        }
        assert host.calls == [("branch",), ("file", "answerable.toml", SHA, str(MAX_CONFIG_BYTES))]
        assert (load.source, load.branch, load.sha, load.found, load.ignored) == (
            "default-branch", "main", SHA, True, [],
        )

    def test_absent_file_means_no_settings(self) -> None:
        load = ConfigLoad()
        assert load_default_branch_config(FakeConfigHost(text=None), "answerable.toml", load) == {}
        assert (load.source, load.found) == ("default-branch", False)

    @pytest.mark.parametrize("which", ["branch_error", "file_error"])
    def test_read_errors_propagate(self, which: str) -> None:
        host = FakeConfigHost(text="", **{which: GitHubError("HTTP 502", status=502)})
        with pytest.raises(GitHubError):
            load_default_branch_config(host, "answerable.toml", ConfigLoad())

    def test_parse_error_gives_no_settings_and_the_line(self) -> None:
        load = ConfigLoad()
        text = "[review]\nmax_files = 7\nverify_findings = = 1\n"
        assert load_default_branch_config(FakeConfigHost(text=text), "answerable.toml", load) == {}
        assert load.parse_error == "line 3"

    @pytest.mark.parametrize(("text", "ignored"), [
        ("[other]\nx = 1\n", []),
        ("review = 3\n", ["review (not a table)"]),
        ("[review]\nmax_flies = 1\nconfig_path = 'x.toml'\nconfig_source = 'local'\n", [
            "max_flies (unknown setting)",
            "config_path (only read from flags and the environment)",
            "config_source (only read from flags and the environment)",
        ]),
    ])
    def test_odd_files(self, text: str, ignored: list[str]) -> None:
        load = ConfigLoad()
        assert load_default_branch_config(FakeConfigHost(text=text), "answerable.toml", load) == {}
        assert load.ignored == ignored


class TestTrustedFileEdits:
    DIFF = (
        "diff --git a/answerable.toml b/answerable.toml\n--- a/answerable.toml\n+++ b/answerable.toml\n"
        "@@ -1 +1 @@\n-a\n+b\n"
        "diff --git a/old.py b/new.py\nsimilarity index 90%\nrename from old.py\nrename to new.py\n"
        "diff --git a/gone.toml b/gone.toml\n--- a/gone.toml\n+++ /dev/null\n"
    )

    def test_paths(self) -> None:
        assert diff_paths(self.DIFF) == {"answerable.toml", "old.py", "new.py", "gone.toml"}

    def test_changed(self) -> None:
        assert changed_trusted_files(self.DIFF, ["gone.toml", "answerable.toml", "x.toml"]) == [
            "gone.toml", "answerable.toml",
        ]
        assert changed_trusted_files(None, ["answerable.toml"]) == []
        assert changed_trusted_files(self.DIFF, []) == []


# Files git writes no "---"/"+++" lines for (a mode-only change, a binary
# file, an empty new file), names with a space or a quote, and a hunk line
# that looks like a header.
HUNKLESS_DIFF = (
    "diff --git a/.github/actions/run/entry.sh b/.github/actions/run/entry.sh\n"
    "old mode 100644\nnew mode 100755\n"
    "diff --git a/.github/actions/run/tool b/.github/actions/run/tool\nnew file mode 100644\n"
    "index 0000000..e899662\nBinary files /dev/null and b/.github/actions/run/tool differ\n"
    "diff --git a/answerable.toml b/answerable.toml\nnew file mode 100644\nindex 0000000..e69de29\n"
    "diff --git a/bun.lockb b/bun.lockb\nindex b51ee0e..c4853ad 100644\n"
    "Binary files a/bun.lockb and b/bun.lockb differ\n"
    "diff --git a/src/my file.py b/src/my file.py\nindex bafc5d9..97f6b42 100644\n"
    "--- a/src/my file.py\t\n+++ b/src/my file.py\t\n@@ -1 +1,2 @@\n x=1\n+y=2\n"
    'diff --git "a/src/qu\\"ote.py" "b/src/qu\\"ote.py"\nnew file mode 100644\n'
    '--- /dev/null\n+++ "b/src/qu\\"ote.py"\n@@ -0,0 +1,2 @@\n+q\n+++ b/.github/workflows/x.yml\n'
)


class TestPathsGitWritesNoHeaderLinesFor:
    def test_paths(self) -> None:
        assert diff_paths(HUNKLESS_DIFF) == {
            ".github/actions/run/entry.sh", ".github/actions/run/tool", "answerable.toml",
            "bun.lockb", "src/my file.py", 'src/qu"ote.py',
        }

    def test_an_empty_trusted_file_is_named(self) -> None:
        assert changed_trusted_files(HUNKLESS_DIFF, ["answerable.toml", "REVIEW.md"]) == [
            "answerable.toml",
        ]


class TestDefaultBranchSource:
    def test_file_settings_reach_the_reviewer_below_env_and_flags(self, monkeypatch: pytest.MonkeyPatch) -> None:
        host = FakeConfigHost(text="[review]\nmax_files = 7\nmax_shards = 3\ngh_timeout = 5\n")
        monkeypatch.setenv("ANSWERABLE_MAX_SHARDS", "4")
        code, mock_cls = _main([*DEFAULT_BRANCH, "--gh-timeout", "9"], host)
        assert code == 0
        kwargs = mock_cls.call_args.kwargs
        assert (kwargs["max_files"], kwargs["max_shards"], kwargs["gh_timeout"]) == (7, 4, 9)
        assert kwargs["settings"].source("max_files") == "file"
        assert ("file", "answerable.toml", SHA, str(MAX_CONFIG_BYTES)) in host.calls

    def test_config_path(self) -> None:
        host = FakeConfigHost(text="[review]\nmax_files = 2\n")
        _main([*DEFAULT_BRANCH, "--config-path", ".github/answerable.toml"], host)
        assert host.calls[1][1] == ".github/answerable.toml"

    def test_config_path_from_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ANSWERABLE_CONFIG_SOURCE", "default-branch")
        monkeypatch.setenv("ANSWERABLE_CONFIG_PATH", "ci/a.toml")
        host = FakeConfigHost()
        _main(BASE_ARGV, host)
        assert host.calls[1][1] == "ci/a.toml"

    def test_bad_config_path_is_a_usage_error(self) -> None:
        code, mock_cls = _main([*DEFAULT_BRANCH, "--config-path", "../x.toml"])
        assert code == 2
        mock_cls.assert_not_called()

    @pytest.mark.parametrize("mode", ["review", "replies"])
    def test_a_failed_read_fails_the_run_closed(
        self, mode: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        out = tmp_path / "out"
        monkeypatch.setenv("GITHUB_OUTPUT", str(out))
        record = tmp_path / "run.json"
        host = FakeConfigHost(file_error=GitHubError("HTTP 500", status=500))
        code, mock_cls = _main([*DEFAULT_BRANCH, "--mode", mode, "--run-record", str(record)], host)
        assert code == 1
        mock_cls.assert_not_called()
        data = json.loads(record.read_text())
        assert (data["result"], data["failure_reason"], data["mode"]) == ("failed-error", "GitHubError", mode)
        assert "result=failed-error" in out.read_text().splitlines()
        assert "::error title=Answerable::Could not read answerable.toml from the default branch" in (
            capsys.readouterr().out
        )

    def test_permission_error_says_what_to_grant(self, caplog: pytest.LogCaptureFixture) -> None:
        host = FakeConfigHost(branch_error=GitHubError("Resource not accessible by integration (HTTP 403)", status=403))
        with caplog.at_level(logging.ERROR):
            code, _ = _main(DEFAULT_BRANCH, host)
        assert code == 1
        assert "contents: read" in caplog.text

    def test_parse_error_is_an_error_annotation_and_the_run_goes_on(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        host = FakeConfigHost(text="[review]\nmax_files = = 0\n")
        code, mock_cls = _main(DEFAULT_BRANCH, host)
        assert code == 0
        assert mock_cls.call_args.kwargs["max_files"] == cli._DEFAULT_MAX_FILES
        assert (
            "::error title=Answerable::answerable.toml on the default branch does not parse (line 2)"
            in capsys.readouterr().out
        )

    def test_ignored_settings_get_one_warning(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        monkeypatch.setenv("ANSWERABLE_MAX_FILES", "lots")
        host = FakeConfigHost(text="[review]\nmax_flies = 1\nconfig_path = 'evil.toml'\nmax_files = 4\n")
        code, mock_cls = _main(DEFAULT_BRANCH, host)
        assert code == 0
        assert mock_cls.call_args.kwargs["max_files"] == 4
        warnings = [line for line in capsys.readouterr().out.splitlines() if line.startswith("::warning")]
        assert warnings == [
            "::warning title=Answerable::Some settings were ignored: max_flies (unknown setting), "
            "config_path (only read from flags and the environment), "
            "ANSWERABLE_MAX_FILES (not an integer)",
        ]

    def test_explicit_config_file_skips_the_fetch(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        explicit = tmp_path / "settings.toml"
        explicit.write_text("[review]\nmax_files = 11\n")
        monkeypatch.setenv("ANSWERABLE_CONFIG", str(explicit))
        host = FakeConfigHost(text="[review]\nmax_files = 99\n")
        with caplog.at_level(logging.INFO):
            code, mock_cls = _main(DEFAULT_BRANCH, host)
        assert code == 0
        assert host.calls == []
        assert mock_cls.call_args.kwargs["max_files"] == 11
        assert "is not read from the default branch" in caplog.text

    def test_pr_edit_of_the_file_gets_a_notice(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        diff = "diff --git a/answerable.toml b/answerable.toml\n--- a/answerable.toml\n+++ b/answerable.toml\n"
        _main(DEFAULT_BRANCH, FakeConfigHost(), result=FakeResult(diff=diff))
        assert (
            "::notice title=Answerable::Changes to answerable.toml apply after merge; "
            "this run read the default branch's version." in capsys.readouterr().out
        )

    def test_a_new_empty_file_gets_a_notice(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        diff = "diff --git a/answerable.toml b/answerable.toml\nnew file mode 100644\nindex 0000000..e69de29\n"
        _main(DEFAULT_BRANCH, FakeConfigHost(), result=FakeResult(diff=diff))
        assert "::notice title=Answerable::Changes to answerable.toml apply after merge" in (
            capsys.readouterr().out
        )

    @pytest.mark.parametrize("diff", ["", "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n"])
    def test_a_file_the_built_diff_left_out_gets_a_notice(
        self, diff: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    ) -> None:
        # GitHub refused the diff (HTTP 406) and gave no patch for the file.
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        result = FakeResult(diff=diff, listed_paths=frozenset({"a.py", "answerable.toml"}))
        _main(DEFAULT_BRANCH, FakeConfigHost(), result=result)
        assert "::notice title=Answerable::Changes to answerable.toml apply after merge" in (
            capsys.readouterr().out
        )

    def test_no_notice_when_the_file_is_not_read_from_the_default_branch(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        diff = "diff --git a/answerable.toml b/answerable.toml\n--- a/answerable.toml\n+++ b/answerable.toml\n"
        with patch("answerable.cli._load_review_defaults", return_value={}):
            _main(BASE_ARGV, result=FakeResult(diff=diff))
        assert "::notice" not in capsys.readouterr().out

    def test_checkout_file_warning_is_not_given_when_the_default_branch_is_read(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / "answerable.toml").write_text("[review]\nmax_files = 0\n")
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        monkeypatch.setenv("ANSWERABLE_IGNORE_REPO_CONFIG", "1")
        code, mock_cls = _main(DEFAULT_BRANCH, FakeConfigHost(text="[review]\nmax_files = 8\n"))
        assert code == 0
        assert mock_cls.call_args.kwargs["max_files"] == 8
        assert "in the checkout is ignored" not in capsys.readouterr().out


class TestMode:
    def test_mode_given_ignores_require_comment_replies_from_the_file(self) -> None:
        host = FakeConfigHost(text="[review]\nrequire_comment_replies = 1\n")
        code, mock_cls = _main([*DEFAULT_BRANCH, "--mode", "review"], host)
        assert code == 0
        mock_cls.return_value.find_unreplied_comments.assert_not_called()
        mock_cls.return_value.post_review.assert_called_once()

    def test_mode_given_ignores_require_comment_replies_from_the_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ANSWERABLE_REQUIRE_COMMENT_REPLIES", "1")
        code, mock_cls = _main([*BASE_ARGV, "--mode", "review"])
        assert code == 0
        mock_cls.return_value.find_unreplied_comments.assert_not_called()

    def test_without_mode_the_setting_still_selects_replies(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ANSWERABLE_REQUIRE_COMMENT_REPLIES", "1")
        code, mock_cls = _main(BASE_ARGV)
        assert code == 0
        mock_cls.return_value.find_unreplied_comments.assert_called_once_with(1)

    def test_a_legacy_quoted_number_still_selects_replies(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    ) -> None:
        # v0.2.0 read require_comment_replies = "1" with int(): the read-only
        # replies check, not a review that posts.
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        (tmp_path / "answerable.toml").write_text('[review]\nrequire_comment_replies = "1"\nmax_files = 3.9\n')
        code, mock_cls = _main(BASE_ARGV)
        assert code == 0
        mock_cls.return_value.find_unreplied_comments.assert_called_once_with(1)
        mock_cls.return_value.post_review.assert_not_called()
        assert mock_cls.call_args.kwargs["max_files"] == 3
        warnings = [line for line in capsys.readouterr().out.splitlines() if line.startswith("::warning")]
        assert (
            "::warning title=Answerable::Some settings use a deprecated form, read as earlier "
            "versions read them: require_comment_replies (write true or false), max_files (write an integer)"
        ) in warnings

    def test_mode_replies(self) -> None:
        code, mock_cls = _main([*BASE_ARGV, "--mode", "replies"])
        assert code == 0
        mock_cls.return_value.find_unreplied_comments.assert_called_once_with(1)

    @pytest.mark.parametrize("argv", [
        ["--mode", "review", "--require-comment-replies"],
        ["--mode", "replies", "--no-require-comment-replies"],
        ["--mode", "comment"],
    ])
    def test_conflicts_are_usage_errors(self, argv: list[str]) -> None:
        code, mock_cls = _main([*BASE_ARGV, *argv])
        assert code == 2
        mock_cls.assert_not_called()

    @pytest.mark.parametrize("argv", [["answerable", "--pr", "1"], ["answerable", "--repo", "o/r"]])
    def test_repo_and_pr_are_required(self, argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
        code, _ = _main(argv)
        assert code == 2
        assert "is required" in capsys.readouterr().err


class TestLocalFiles:
    def test_explicit_file_in_the_checkout_keeps_only_legacy_keys_under_actions(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / "answerable.toml").write_text("[review]\nmax_files = 3\njob_summary = false\n")
        monkeypatch.setenv("ANSWERABLE_CONFIG", "answerable.toml")
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        summary = tmp_path / "summary.md"
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
        code, mock_cls = _main(BASE_ARGV)
        assert code == 0
        assert mock_cls.call_args.kwargs["max_files"] == 3
        assert mock_cls.call_args.kwargs["settings"].job_summary is True
        assert summary.is_file()
        assert "job_summary (the file is in the checkout)" in capsys.readouterr().out

    def test_explicit_file_outside_the_checkout_is_fully_read(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        checkout = tmp_path / "checkout"
        checkout.mkdir()
        monkeypatch.chdir(checkout)
        outside = tmp_path / "settings.toml"
        outside.write_text("[review]\njob_summary = false\n")
        monkeypatch.setenv("ANSWERABLE_CONFIG", str(outside))
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        summary = tmp_path / "summary.md"
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
        code, mock_cls = _main(BASE_ARGV)
        assert code == 0
        assert mock_cls.call_args.kwargs["settings"].job_summary is False
        assert not summary.exists()

    def test_symlink_into_the_checkout_counts_as_the_checkout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        checkout = tmp_path / "checkout"
        checkout.mkdir()
        (checkout / "answerable.toml").write_text("[review]\njob_summary = false\n")
        link = tmp_path / "settings.toml"
        link.symlink_to(checkout / "answerable.toml")
        monkeypatch.chdir(checkout)
        monkeypatch.setenv("ANSWERABLE_CONFIG", str(link))
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        _, mock_cls = _main(BASE_ARGV)
        assert mock_cls.call_args.kwargs["settings"].job_summary is True

    def test_local_parse_error_is_a_warning(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / "answerable.toml").write_text("[review\n")
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        code, _ = _main(BASE_ARGV)
        assert code == 0
        assert "Some settings were ignored: answerable.toml (does not parse, line 1)" in capsys.readouterr().out

    def test_load_records_the_file(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / "answerable.toml").write_text("[review]\nmax_files = 3\n")
        load = ConfigLoad()
        assert cli._load_review_defaults(load) == {"max_files": 3}
        assert (load.source, load.found) == ("local", True)
        assert load.path is not None and load.path.endswith("answerable.toml")


class TestReportEndToEnd:
    @staticmethod
    def _outputs(path: Path) -> dict[str, Any]:
        return dict(line.split("=", 1) for line in path.read_text().splitlines())

    def test_review_with_a_posted_finding(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        out, summary = tmp_path / "out", tmp_path / "summary.md"
        monkeypatch.setenv("GITHUB_OUTPUT", str(out))
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
        finding = FakeFinding(title="Off by one ![x](https://evil.example/p.png)")
        code, _ = _main(BASE_ARGV, result=FakeResult(findings=[finding]), posted=[finding])
        assert code == 1
        outputs = self._outputs(out)
        assert (outputs["outcome"], outputs["result"], outputs["posted-count"], outputs["blocking-count"]) == (
            "failed", "failed-findings", "1", "1",
        )
        text = summary.read_text()
        assert "## Answerable review: failed: new findings" in text
        assert "- `bug` `a.py:3` `Off by one ![x](https://evil.example/p.png)`" in text

    def test_replies_with_an_unanswered_finding(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from answerable.review import ReviewThread

        out = tmp_path / "out"
        monkeypatch.setenv("GITHUB_OUTPUT", str(out))
        thread = ReviewThread(thread_id="t", comment_id=1, path="b.py", body="🐛 **Leak**", all_bodies="", line=4)
        code, _ = _main([*BASE_ARGV, "--mode", "replies"], unreplied=UnrepliedComments(inline=[thread]))
        assert code == 1
        outputs = self._outputs(out)
        assert (outputs["result"], outputs["unanswered-count"], outputs["posted-count"]) == (
            "failed-unanswered", "1", "0",
        )

    def test_dry_run(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        out = tmp_path / "out"
        monkeypatch.setenv("GITHUB_OUTPUT", str(out))
        code, _ = _main([*BASE_ARGV, "--dry-run"], result=FakeResult(findings=[FakeFinding()]))
        assert code == 1
        outputs = self._outputs(out)
        assert (outputs["result"], outputs["posted-count"], outputs["blocking-count"]) == (
            "failed-findings", "0", "1",
        )

    def test_no_job_summary(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        summary = tmp_path / "summary.md"
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
        code, _ = _main([*BASE_ARGV, "--no-job-summary"])
        assert code == 0
        assert not summary.exists()

    def test_unexpected_crash_still_reports(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        out = tmp_path / "out"
        monkeypatch.setenv("GITHUB_OUTPUT", str(out))
        with (
            patch.object(sys, "argv", BASE_ARGV),
            patch("answerable.cli.PRReviewer", side_effect=KeyboardInterrupt()),
            pytest.raises(KeyboardInterrupt),
        ):
            cli.main()
        assert self._outputs(out)["result"] == "failed-error"
