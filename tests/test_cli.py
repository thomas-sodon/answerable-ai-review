"""Tests for answerable.cli — all external calls are mocked."""

from __future__ import annotations

import json
import logging
import re
import subprocess
import sys
from collections import Counter
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import claude_agent_sdk
import pytest
from claude_agent_sdk.types import AssistantMessage, ResultMessage, ToolUseBlock

from answerable import __version__
from answerable import cli as review_pr_mod
from answerable.github import GitHubError
from answerable.markers import _ALL_COMMENT_TERMINAL_MARKERS
from answerable.report import RunReport
from answerable.review import (
    _OVERFLOW_ACK_SENTINEL,
    ACK_FIX_HELD_BACK,
    ACK_IN_REVIEW,
    ACK_NO_WRITE,
    ACK_NOT_FIRST,
    ACK_WITHOUT_MARKER,
    ACK_WITHOUT_VERDICT,
    OverflowFinding,
    PostReviewResult,
    ReviewThread,
    UnrepliedComments,
    _parse_overflow_ack,
)
from answerable.scope import Coverage
from answerable.sdk import QueryResult, QueryUsage, RunStats
from answerable.settings import Settings
from answerable.shard import Unreviewed

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@dataclass
class FakeResult:
    """Minimal stand-in for ReviewResult."""

    summary: str
    findings: list[object]
    diff: str | None = None
    refuted: list[object] = field(default_factory=list)
    revised: list[object] = field(default_factory=list)
    duplicates: list[object] = field(default_factory=list)
    persisting: list[object] = field(default_factory=list)
    fixed: list[object] = field(default_factory=list)
    rejected: list[object] = field(default_factory=list)
    unusable: list[str] = field(default_factory=list)
    incomplete: list[str] = field(default_factory=list)
    unreviewed: Unreviewed = field(default_factory=Unreviewed)
    coverage: object = None


@dataclass
class FakeFinding:
    severity: str
    file: str = "a.py"
    line: int = 1
    title: str = "T"
    description: str = "D"


BUG_FINDING = FakeFinding(severity="bug")
SUGGESTION_FINDING = FakeFinding(severity="suggestion")

BASE_ARGV = ["answerable", "--repo", "owner/repo", "--pr", "1"]


def _assert_reviewer_kwargs(mock_cls: MagicMock, **expected: object) -> None:
    """PRReviewer was built once with *expected* among its keyword arguments,
    and with settings that agree with them."""
    mock_cls.assert_called_once()
    kwargs = mock_cls.call_args.kwargs
    assert {key: kwargs[key] for key in expected} == expected
    settings = kwargs["settings"]
    assert isinstance(settings, Settings)
    names = {"resolve_fixed": "resolve_fixed_threads"}
    for key, value in expected.items():
        if key != "github_repo":
            assert settings.get(names.get(key, key)) == value, key


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestPostFailureExitsOne:
    """post_review() exception must exit 1 to surface infra failures in CI."""

    def test_post_failure_with_bugs_exits_one(self) -> None:
        """When post_review raises and there are bug findings, exit 1."""
        result = FakeResult(summary="s", findings=[BUG_FINDING])

        with (
            patch.object(sys, "argv", BASE_ARGV),
            patch("answerable.cli.PRReviewer") as mock_cls,
            patch("answerable.cli.asyncio") as mock_asyncio,
        ):
            mock_asyncio.run.return_value = result
            mock_cls.return_value.post_review.side_effect = RuntimeError("API down")

            with pytest.raises(SystemExit) as exc:
                review_pr_mod.main()

            assert exc.value.code == 1

    def test_post_failure_with_suggestions_exits_one(self) -> None:
        """When post_review raises and there are only suggestions, exit 1."""
        result = FakeResult(summary="s", findings=[SUGGESTION_FINDING])

        with (
            patch.object(sys, "argv", BASE_ARGV),
            patch("answerable.cli.PRReviewer") as mock_cls,
            patch("answerable.cli.asyncio") as mock_asyncio,
        ):
            mock_asyncio.run.return_value = result
            mock_cls.return_value.post_review.side_effect = RuntimeError("API down")

            with pytest.raises(SystemExit) as exc:
                review_pr_mod.main()

            assert exc.value.code == 1


class TestReviewExceptionExitsOne:
    """When reviewer.review() itself fails, exit 1."""

    def test_review_exception_exits_one(self) -> None:
        with (
            patch.object(sys, "argv", BASE_ARGV),
            patch("answerable.cli.PRReviewer"),
            patch("answerable.cli.asyncio") as mock_asyncio,
        ):
            mock_asyncio.run.side_effect = RuntimeError("SDK crash")

            with pytest.raises(SystemExit) as exc:
                review_pr_mod.main()

            assert exc.value.code == 1


def _post_result(
    posted: list[object] | None = None,
    reopened: list[object] | None = None,
    filtered: list[object] | None = None,
    skipped: list[object] | None = None,
) -> PostReviewResult:
    """Build a PostReviewResult with optional overrides."""
    return PostReviewResult(
        posted=posted or [],   # type: ignore[arg-type]
        reopened=reopened or [],  # type: ignore[arg-type]
        filtered=filtered or [],  # type: ignore[arg-type]
        skipped=skipped or [],  # type: ignore[arg-type]
    )


class TestNormalFlow:
    """Happy-path exit codes."""

    def test_bug_findings_exit_one(self) -> None:
        result = FakeResult(summary="s", findings=[BUG_FINDING])

        with (
            patch.object(sys, "argv", BASE_ARGV),
            patch("answerable.cli.PRReviewer") as mock_cls,
            patch("answerable.cli.asyncio") as mock_asyncio,
        ):
            mock_asyncio.run.return_value = result
            mock_cls.return_value.post_review.return_value = _post_result(
                posted=[BUG_FINDING],
            )

            with pytest.raises(SystemExit) as exc:
                review_pr_mod.main()

            assert exc.value.code == 1
            mock_cls.return_value.post_review.assert_called_once()

    def test_suggestion_findings_exit_one(self) -> None:
        """A posted suggestion now blocks the PR — any comment fails the job."""
        result = FakeResult(summary="s", findings=[SUGGESTION_FINDING])

        with (
            patch.object(sys, "argv", BASE_ARGV),
            patch("answerable.cli.PRReviewer") as mock_cls,
            patch("answerable.cli.asyncio") as mock_asyncio,
        ):
            mock_asyncio.run.return_value = result
            mock_cls.return_value.post_review.return_value = _post_result(
                posted=[SUGGESTION_FINDING],
            )

            with pytest.raises(SystemExit) as exc:
                review_pr_mod.main()

            assert exc.value.code == 1
            mock_cls.return_value.post_review.assert_called_once()

    def test_no_findings_exit_zero(self) -> None:
        result = FakeResult(summary="clean", findings=[])

        with (
            patch.object(sys, "argv", BASE_ARGV),
            patch("answerable.cli.PRReviewer") as mock_cls,
            patch("answerable.cli.asyncio") as mock_asyncio,
        ):
            mock_asyncio.run.return_value = result
            mock_cls.return_value.post_review.return_value = _post_result()
            review_pr_mod.main()  # should not raise

    def test_bug_findings_all_filtered_exit_zero(self) -> None:
        """When all bug findings are filtered (tracked by issues), exit 0."""
        result = FakeResult(summary="s", findings=[BUG_FINDING])

        with (
            patch.object(sys, "argv", BASE_ARGV),
            patch("answerable.cli.PRReviewer") as mock_cls,
            patch("answerable.cli.asyncio") as mock_asyncio,
        ):
            mock_asyncio.run.return_value = result
            mock_cls.return_value.post_review.return_value = _post_result(
                filtered=[BUG_FINDING],
            )
            review_pr_mod.main()  # should not raise — all bugs were filtered


class TestAnyPostedFindingBlocks:
    """Any newly posted or reopened finding blocks the PR, regardless of severity.

    The exit gate keys off ``post_result.posted + reopened`` — the freshly
    produced comments — not the finding severity. So a bug, a suggestion, a nit,
    or even a hallucinated severity value like 'warning' all exit 1 once posted.
    Findings that were filtered/skipped (already tracked or threaded) are not in
    that set and do not block (covered by TestNormalFlow / TestPostReviewLogBranches).
    """

    def test_hallucinated_severity_posted_exits_one_normal_flow(self) -> None:
        """A posted finding with a hallucinated severity blocks the PR."""
        hallucinated = FakeFinding(severity="warning")
        result = FakeResult(summary="s", findings=[hallucinated])

        with (
            patch.object(sys, "argv", BASE_ARGV),
            patch("answerable.cli.PRReviewer") as mock_cls,
            patch("answerable.cli.asyncio") as mock_asyncio,
        ):
            mock_asyncio.run.return_value = result
            mock_cls.return_value.post_review.return_value = _post_result(
                posted=[hallucinated],
            )

            with pytest.raises(SystemExit) as exc:
                review_pr_mod.main()

            assert exc.value.code == 1

    def test_hallucinated_severity_posted_exits_one_dry_run(self) -> None:
        """Dry-run with an actioned hallucinated-severity finding also exits 1."""
        hallucinated = FakeFinding(severity="critical")
        result = FakeResult(summary="s", findings=[hallucinated])

        with (
            patch.object(sys, "argv", [*BASE_ARGV, "--dry-run"]),
            patch("answerable.cli.PRReviewer") as mock_cls,
            patch("answerable.cli.asyncio") as mock_asyncio,
        ):
            mock_asyncio.run.return_value = result
            reviewer = mock_cls.return_value
            reviewer._filter_tracked_findings.return_value = [hallucinated]
            reviewer._categorize_by_thread_state.return_value = (
                [hallucinated], [], [],
            )

            with pytest.raises(SystemExit) as exc:
                review_pr_mod.main()

            assert exc.value.code == 1
            reviewer.post_review.assert_not_called()

    def test_nit_posted_exits_one(self) -> None:
        """A posted nit — the lowest severity — still blocks the PR."""
        nit = FakeFinding(severity="nit")
        result = FakeResult(summary="s", findings=[nit])

        with (
            patch.object(sys, "argv", BASE_ARGV),
            patch("answerable.cli.PRReviewer") as mock_cls,
            patch("answerable.cli.asyncio") as mock_asyncio,
        ):
            mock_asyncio.run.return_value = result
            mock_cls.return_value.post_review.return_value = _post_result(
                posted=[nit],
            )

            with pytest.raises(SystemExit) as exc:
                review_pr_mod.main()

            assert exc.value.code == 1

    def test_reopened_finding_exits_one(self) -> None:
        """A finding that gets a 'defect persists' reply also blocks the PR."""
        bug = FakeFinding(severity="bug")
        result = FakeResult(summary="s", findings=[bug])

        with (
            patch.object(sys, "argv", BASE_ARGV),
            patch("answerable.cli.PRReviewer") as mock_cls,
            patch("answerable.cli.asyncio") as mock_asyncio,
        ):
            mock_asyncio.run.return_value = result
            mock_cls.return_value.post_review.return_value = _post_result(
                reopened=[bug],
            )

            with pytest.raises(SystemExit) as exc:
                review_pr_mod.main()

            assert exc.value.code == 1


class TestDryRun:
    """Dry-run mode prints findings and never calls post_review."""

    def test_dry_run_bug_exits_one(self) -> None:
        result = FakeResult(summary="s", findings=[BUG_FINDING])

        with (
            patch.object(sys, "argv", [*BASE_ARGV, "--dry-run"]),
            patch("answerable.cli.PRReviewer") as mock_cls,
            patch("answerable.cli.asyncio") as mock_asyncio,
        ):
            mock_asyncio.run.return_value = result

            with pytest.raises(SystemExit) as exc:
                review_pr_mod.main()

            assert exc.value.code == 1
            mock_cls.return_value.post_review.assert_not_called()

    def test_dry_run_suggestion_exits_one(self) -> None:
        """A suggestion that would be posted blocks the PR in dry-run too."""
        result = FakeResult(summary="s", findings=[SUGGESTION_FINDING])

        with (
            patch.object(sys, "argv", [*BASE_ARGV, "--dry-run"]),
            patch("answerable.cli.PRReviewer") as mock_cls,
            patch("answerable.cli.asyncio") as mock_asyncio,
        ):
            mock_asyncio.run.return_value = result
            reviewer = mock_cls.return_value
            reviewer._filter_tracked_findings.return_value = [SUGGESTION_FINDING]
            reviewer._categorize_by_thread_state.return_value = (
                [SUGGESTION_FINDING], [], [],
            )

            with pytest.raises(SystemExit) as exc:
                review_pr_mod.main()

            assert exc.value.code == 1
            reviewer.post_review.assert_not_called()

    def test_dry_run_filter_with_findings_uses_categorize_result(self) -> None:
        """Covers the success path of dry-run filtering: the ``new`` and
        ``reopen`` findings that no issue tracks become the actioned set."""
        result = FakeResult(summary="s", findings=[BUG_FINDING, SUGGESTION_FINDING])

        with (
            patch.object(sys, "argv", [*BASE_ARGV, "--dry-run"]),
            patch("answerable.cli.PRReviewer") as mock_cls,
            patch("answerable.cli.asyncio") as mock_asyncio,
        ):
            mock_asyncio.run.return_value = result
            reviewer = mock_cls.return_value
            # Real list return types so tuple-unpacking in cli.py:113 works.
            reviewer._filter_tracked_findings.return_value = [BUG_FINDING]
            reviewer._categorize_by_thread_state.return_value = ([BUG_FINDING], [], [])

            with pytest.raises(SystemExit) as exc:
                review_pr_mod.main()

            # A bug survived filtering → exit 1.
            assert exc.value.code == 1
            # Threads are matched against every finding, as in a real run.
            reviewer._categorize_by_thread_state.assert_called_once_with(1, result.findings)
            reviewer._filter_tracked_findings.assert_called_once_with([BUG_FINDING], 1)
            reviewer.post_review.assert_not_called()

    def test_dry_run_all_tracked_passes(self) -> None:
        """Findings that open issues track would not be posted: exit 0."""
        result = FakeResult(summary="s", findings=[BUG_FINDING])

        with (
            patch.object(sys, "argv", [*BASE_ARGV, "--dry-run"]),
            patch("answerable.cli.PRReviewer") as mock_cls,
            patch("answerable.cli.asyncio") as mock_asyncio,
        ):
            mock_asyncio.run.return_value = result
            reviewer = mock_cls.return_value
            reviewer._categorize_by_thread_state.return_value = ([BUG_FINDING], [], [])
            reviewer._filter_tracked_findings.return_value = []

            with pytest.raises(SystemExit) as exc:
                review_pr_mod.main()

            # No findings actioned → exit 0 even though the raw result had a bug.
            assert exc.value.code == 0
            reviewer._filter_tracked_findings.assert_called_once_with(
                result.findings, 1,
            )


class TestPostReviewLogBranches:
    """Cover post_result.disputed and post_result.skipped logging."""

    def test_disputed_logged(self, caplog: pytest.LogCaptureFixture) -> None:
        result = FakeResult(summary="s", findings=[SUGGESTION_FINDING])

        with (
            patch.object(sys, "argv", BASE_ARGV),
            patch("answerable.cli.PRReviewer") as mock_cls,
            patch("answerable.cli.asyncio") as mock_asyncio,
            caplog.at_level(logging.INFO, logger="answerable.cli"),
        ):
            mock_asyncio.run.return_value = result
            mock_cls.return_value.post_review.return_value = _post_result(
                posted=[SUGGESTION_FINDING],
            )
            mock_cls.return_value.post_review.return_value.disputed = [SUGGESTION_FINDING]

            # The disputed escalation is logged before the exit gate fires; the
            # posted suggestion then fails the job.
            with pytest.raises(SystemExit) as exc:
                review_pr_mod.main()

        assert exc.value.code == 1
        assert "Escalated 1 disputed finding" in caplog.text

    def test_skipped_logged(self, caplog: pytest.LogCaptureFixture) -> None:
        result = FakeResult(summary="s", findings=[SUGGESTION_FINDING])

        with (
            patch.object(sys, "argv", BASE_ARGV),
            patch("answerable.cli.PRReviewer") as mock_cls,
            patch("answerable.cli.asyncio") as mock_asyncio,
            caplog.at_level(logging.INFO, logger="answerable.cli"),
        ):
            mock_asyncio.run.return_value = result
            mock_cls.return_value.post_review.return_value = _post_result(
                skipped=[SUGGESTION_FINDING],
            )
            review_pr_mod.main()

        assert "Skipped 1 finding" in caplog.text


class TestDryRunFilteringFallback:
    """Cover dry-run filtering exception fallback (lines 116-118)."""

    def test_filter_exception_falls_back_to_raw(self) -> None:
        result = FakeResult(summary="s", findings=[BUG_FINDING])

        with (
            patch.object(sys, "argv", [*BASE_ARGV, "--dry-run"]),
            patch("answerable.cli.PRReviewer") as mock_cls,
            patch("answerable.cli.asyncio") as mock_asyncio,
        ):
            mock_asyncio.run.return_value = result
            mock_cls.return_value._filter_tracked_findings.side_effect = RuntimeError("API fail")

            with pytest.raises(SystemExit) as exc:
                review_pr_mod.main()

            # Bug finding present → exit 1 (fallback to raw findings)
            assert exc.value.code == 1


class TestTomlConfigParsingException:
    """Cover the TOML parse-error branch."""

    def test_malformed_toml_returns_empty(self, tmp_path: Path) -> None:
        toml_file = tmp_path / "cwd" / "answerable.toml"
        toml_file.parent.mkdir()
        toml_file.write_text("{{{invalid toml content")

        from answerable.cli import _load_review_defaults

        with patch("answerable.cli.Path.cwd", return_value=tmp_path / "cwd"):
            result = _load_review_defaults()

        assert result == {}


class TestTomlConfigIntegration:
    """Verify answerable.cli loads defaults from answerable.toml."""

    def test_defaults_are_sensible(self) -> None:
        """CLI module-level defaults must have expected values."""
        assert review_pr_mod._DEFAULT_MAX_DIFF_CHARS == 80_000
        assert review_pr_mod._DEFAULT_MAX_FILES == 50
        assert review_pr_mod._DEFAULT_GH_TIMEOUT == 30

    def test_gh_timeout_passed_to_reviewer(self) -> None:
        """PRReviewer must receive hardcoded defaults when TOML has no [review] section."""
        result = FakeResult(summary="clean", findings=[])

        with (
            patch.object(sys, "argv", BASE_ARGV),
            patch("answerable.cli._load_review_defaults", return_value={}),
            patch("answerable.cli.PRReviewer") as mock_cls,
            patch("answerable.cli.asyncio") as mock_asyncio,
        ):
            mock_asyncio.run.return_value = result
            mock_cls.return_value.post_review.return_value = _post_result()
            review_pr_mod.main()

            _assert_reviewer_kwargs(mock_cls,
                github_repo="owner/repo",
                max_diff_chars=review_pr_mod._DEFAULT_MAX_DIFF_CHARS,
                max_files=review_pr_mod._DEFAULT_MAX_FILES,
                max_shards=review_pr_mod._DEFAULT_MAX_SHARDS,
                gh_timeout=review_pr_mod._DEFAULT_GH_TIMEOUT,
                verify_findings=True,
                dedupe_findings=True,
                resolve_fixed=True,
                trusted_bots="",
            )

    def test_gh_timeout_cli_override(self) -> None:
        """--gh-timeout CLI arg must override the TOML default."""
        result = FakeResult(summary="clean", findings=[])

        with (
            patch.object(sys, "argv", [*BASE_ARGV, "--gh-timeout", "60"]),
            patch("answerable.cli.PRReviewer") as mock_cls,
            patch("answerable.cli.asyncio") as mock_asyncio,
        ):
            mock_asyncio.run.return_value = result
            mock_cls.return_value.post_review.return_value = _post_result()
            review_pr_mod.main()

            _assert_reviewer_kwargs(mock_cls,
                github_repo="owner/repo",
                max_diff_chars=review_pr_mod._DEFAULT_MAX_DIFF_CHARS,
                max_files=review_pr_mod._DEFAULT_MAX_FILES,
                max_shards=review_pr_mod._DEFAULT_MAX_SHARDS,
                gh_timeout=60,
                verify_findings=True,
                dedupe_findings=True,
                resolve_fixed=True,
                trusted_bots="",
            )


class TestLoadReviewDefaults:
    """Verify _load_review_defaults handles edge cases correctly."""

    def test_empty_review_section_skipped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A config file without a [review] section should not stop the search.

        The first candidate (ANSWERABLE_CONFIG) has no [review]; the second
        (answerable.toml) has it.  The function should skip the first and
        return values from the second.
        """
        cwd = tmp_path / "cwd"
        cwd.mkdir()
        # First candidate: the explicit config exists but [review] is absent
        explicit = tmp_path / "explicit.toml"
        explicit.write_text("[timeouts]\ngit = 30\n")
        monkeypatch.setenv("ANSWERABLE_CONFIG", str(explicit))
        # Second candidate: answerable.toml with [review] section
        (cwd / "answerable.toml").write_text(
            "[review]\nmax_diff_chars = 50000\nmax_files = 25\ngh_timeout = 15\n"
        )

        from answerable.cli import _load_review_defaults

        with patch("answerable.cli.Path.cwd", return_value=cwd):
            result = _load_review_defaults()

        assert result["max_diff_chars"] == 50000
        assert result["max_files"] == 25
        assert result["gh_timeout"] == 15

    def test_no_toml_returns_empty(self, tmp_path: Path) -> None:
        """When no answerable.toml exists, return empty dict."""
        from answerable.cli import _load_review_defaults

        with patch("answerable.cli.Path.cwd", return_value=tmp_path / "also_nonexistent"):
            result = _load_review_defaults()

        assert result == {}

    def test_review_section_with_values(self, tmp_path: Path) -> None:
        """When answerable.toml has a populated [review] section, values are returned."""
        from answerable.cli import _load_review_defaults

        toml_file = tmp_path / "cwd" / "answerable.toml"
        toml_file.parent.mkdir()
        toml_file.write_text(
            "[review]\nmax_diff_chars = 100000\nmax_files = 75\ngh_timeout = 45\n"
        )

        with patch("answerable.cli.Path.cwd", return_value=tmp_path / "cwd"):
            result = _load_review_defaults()

        assert result["max_diff_chars"] == 100000
        assert result["max_files"] == 75
        assert result["gh_timeout"] == 45


class TestAdvisorySeveritiesRemoved:
    """_ADVISORY_SEVERITIES must not exist as dead code in cli.py."""

    def test_advisory_severities_constant_is_removed(self) -> None:
        """Verify _ADVISORY_SEVERITIES has been removed from cli.py (was dead code)."""
        import ast
        import pathlib

        source = pathlib.Path(review_pr_mod.__file__).read_text()
        tree = ast.parse(source)

        usages = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.Name) and node.id == "_ADVISORY_SEVERITIES"
        ]
        definitions = [n for n in usages if isinstance(n.ctx, ast.Store)]

        assert len(definitions) == 0, (
            "_ADVISORY_SEVERITIES is dead code and should have been removed from cli.py"
        )


class TestRequireCommentReplies:
    """--require-comment-replies check-only gate.

    The flag turns the run into a read-only reply-coverage audit: the diff
    review and posting are skipped entirely (reviewer.review / asyncio.run are
    never called), and the exit code reflects whether any of the reviewer's own
    findings still lack an answer.
    """

    @staticmethod
    def _thread(body: str) -> ReviewThread:
        return ReviewThread(
            thread_id="t1",
            comment_id=1,
            path="a.py",
            body=body,
            reply_bodies=[],
        )

    @staticmethod
    def _overflow() -> OverflowFinding:
        return OverflowFinding(
            fingerprint="of-abc12345",
            file="b.py",
            line=10,
            severity="bug",
            title="Overflow finding",
            description="d",
        )

    def test_unreplied_findings_exit_one_and_skip_review(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        """≥1 unreplied finding → exit 1; review/asyncio.run never called; logged."""
        report = UnrepliedComments(
            inline=[self._thread("🐛 **Bare finding**\nDetails")],
            inline_notes={"t1": "No one has replied."},
            overflow=[self._overflow()],
        )

        with (
            patch.object(sys, "argv", [*BASE_ARGV, "--require-comment-replies"]),
            patch("answerable.cli.PRReviewer") as mock_cls,
            patch("answerable.cli.asyncio") as mock_asyncio,
            caplog.at_level(logging.INFO, logger="answerable.cli"),
        ):
            reviewer = mock_cls.return_value
            reviewer.find_unreplied_comments.return_value = report

            with pytest.raises(SystemExit) as exc:
                review_pr_mod.main()

        assert exc.value.code == 1
        reviewer.find_unreplied_comments.assert_called_once_with(1)
        reviewer.review.assert_not_called()
        mock_asyncio.run.assert_not_called()
        assert 'Unanswered: a.py "Bare finding". No one has replied. Someone with write access has to' in caplog.text
        assert 'Unanswered: of-abc12345 b.py:10 "Overflow finding": No PR comment' in caplog.text
        assert "Failing check: 2 unanswered finding(s)" in caplog.text

    @pytest.mark.parametrize("in_actions", [True, False])
    def test_unanswered_overflow_finding_says_how_to_answer(
        self,
        in_actions: bool,
        caplog: pytest.LogCaptureFixture,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An overflow finding has no thread, so the failing gate spells out
        what an answer is — the marker, the handle and every verdict phrase — in
        the log, and as an error annotation when it runs in GitHub Actions."""
        if in_actions:
            monkeypatch.setenv("GITHUB_ACTIONS", "true")
        else:
            monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
        report = UnrepliedComments(overflow=[self._overflow()])

        with (
            patch.object(sys, "argv", [*BASE_ARGV, "--require-comment-replies"]),
            patch("answerable.cli.PRReviewer") as mock_cls,
            caplog.at_level(logging.INFO, logger="answerable.cli"),
        ):
            mock_cls.return_value.find_unreplied_comments.return_value = report
            with pytest.raises(SystemExit) as exc:
                review_pr_mod.main()

        assert exc.value.code == 1
        how_to = review_pr_mod._OVERFLOW_ANSWER_HELP
        assert how_to in caplog.text
        assert _OVERFLOW_ACK_SENTINEL in how_to
        assert "not a review" in how_to
        assert "of-<hash> handle" in how_to
        assert "only the first handle on a line is counted" in how_to
        for phrase in _ALL_COMMENT_TERMINAL_MARKERS:
            assert phrase in how_to
        assert "\n" not in how_to, "an Actions annotation is one line"
        assert how_to.isascii(), "stdout is not UTF-8 on every runner"
        # The example it gives is one the gate counts.
        example = how_to.split("Example line: ", 1)[1].split(". One finding", 1)[0]
        assert _parse_overflow_ack([f"{_OVERFLOW_ACK_SENTINEL}\n- {example}"]) == {"of-1a2b3c4d"}
        assert "an acknowledgement" not in caplog.text, "nobody tried to acknowledge it"
        out = capsys.readouterr().out
        assert (f"::error title=Answerable::{how_to}" in out) is in_actions

    @pytest.mark.parametrize(("reason", "expected"), [
        (ACK_NO_WRITE, "an acknowledgement comment answers this handle, but its author doesn't have write access"),
        (ACK_WITHOUT_VERDICT, "an acknowledgement comment lists this handle, but on a line with no verdict"),
        (ACK_FIX_HELD_BACK, "an acknowledgement comment gives this handle a fix in plain words, but a word"),
        (ACK_NOT_FIRST, "an acknowledgement comment lists this handle after another one on the same line"),
        (ACK_IN_REVIEW, "an acknowledgement for this handle was submitted as a review"),
        (ACK_WITHOUT_MARKER, "a PR comment gives this handle a verdict, but the comment lacks the"),
    ])
    def test_uncounted_acknowledgement_is_explained(
        self, reason: str, expected: str, caplog: pytest.LogCaptureFixture,
    ) -> None:
        """When someone did write an acknowledgement that the gate does not
        count, the log says which finding and why, on its line."""
        report = UnrepliedComments(
            overflow=[self._overflow()],
            overflow_notes={"of-abc12345": reason},
        )

        with (
            patch.object(sys, "argv", [*BASE_ARGV, "--require-comment-replies"]),
            patch("answerable.cli.PRReviewer") as mock_cls,
            caplog.at_level(logging.INFO, logger="answerable.cli"),
        ):
            mock_cls.return_value.find_unreplied_comments.return_value = report
            with pytest.raises(SystemExit) as exc:
                review_pr_mod.main()

        assert exc.value.code == 1
        (line,) = [m for r in caplog.records if (m := r.getMessage()).startswith("Unanswered: ")]
        assert line.startswith(f'Unanswered: of-abc12345 b.py:10 "Overflow finding": {expected}')

    def test_inline_only_failure_does_not_mention_overflow(
        self, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An unanswered inline thread is answered by replying on it; the
        overflow instructions would only be noise there."""
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        report = UnrepliedComments(inline=[self._thread("🐛 **Bare finding**\nDetails")])

        with (
            patch.object(sys, "argv", [*BASE_ARGV, "--require-comment-replies"]),
            patch("answerable.cli.PRReviewer") as mock_cls,
            caplog.at_level(logging.INFO, logger="answerable.cli"),
        ):
            mock_cls.return_value.find_unreplied_comments.return_value = report
            with pytest.raises(SystemExit):
                review_pr_mod.main()

        assert review_pr_mod._OVERFLOW_ANSWER_HELP not in caplog.text
        out = capsys.readouterr().out
        assert out.count("::error") == 1
        assert "tracked in #<issue>" in out

    def test_no_unreplied_findings_exit_zero(self) -> None:
        """A genuinely empty report → exit 0; review/asyncio.run never called.

        This is the all-replied case only. A gh/GraphQL outage no longer maps to
        an empty report: ``find_unreplied_comments`` probes connectivity first
        and raises on a failure, so the gate fails closed (exit 1) — covered by
        ``test_check_failure_exits_one`` here and by
        ``test_find_unreplied_comments_fails_closed_on_connectivity_outage`` in
        test_review.py — instead of being mistaken for "all comments replied".
        """
        with (
            patch.object(sys, "argv", [*BASE_ARGV, "--require-comment-replies"]),
            patch("answerable.cli.PRReviewer") as mock_cls,
            patch("answerable.cli.asyncio") as mock_asyncio,
        ):
            reviewer = mock_cls.return_value
            reviewer.find_unreplied_comments.return_value = UnrepliedComments()

            with pytest.raises(SystemExit) as exc:
                review_pr_mod.main()

        assert exc.value.code == 0
        reviewer.find_unreplied_comments.assert_called_once_with(1)
        reviewer.review.assert_not_called()
        mock_asyncio.run.assert_not_called()

    def test_check_failure_exits_one(self) -> None:
        """An exception from find_unreplied_comments surfaces as exit 1."""
        with (
            patch.object(sys, "argv", [*BASE_ARGV, "--require-comment-replies"]),
            patch("answerable.cli.PRReviewer") as mock_cls,
            patch("answerable.cli.asyncio") as mock_asyncio,
        ):
            reviewer = mock_cls.return_value
            reviewer.find_unreplied_comments.side_effect = RuntimeError("gh down")

            with pytest.raises(SystemExit) as exc:
                review_pr_mod.main()

        assert exc.value.code == 1
        mock_asyncio.run.assert_not_called()

    def test_toml_default_honored_without_flag(self) -> None:
        """A truthy [review] require_comment_replies default enables the gate."""
        with (
            patch.object(sys, "argv", BASE_ARGV),
            patch(
                "answerable.cli._load_review_defaults",
                return_value={"require_comment_replies": 1},
            ),
            patch("answerable.cli.PRReviewer") as mock_cls,
            patch("answerable.cli.asyncio") as mock_asyncio,
        ):
            reviewer = mock_cls.return_value
            reviewer.find_unreplied_comments.return_value = UnrepliedComments()

            with pytest.raises(SystemExit) as exc:
                review_pr_mod.main()

        assert exc.value.code == 0
        reviewer.find_unreplied_comments.assert_called_once_with(1)
        mock_asyncio.run.assert_not_called()


class TestTomlDefaultsNotFrozenAtImport:
    """Defaults must be resolved at main() call time, not import time."""

    def test_main_calls_load_review_defaults_at_invocation(self) -> None:
        """Patching _load_review_defaults must affect the next main() call."""
        result = FakeResult(summary="clean", findings=[])
        custom_defaults = {"max_diff_chars": 12345, "max_files": 7, "gh_timeout": 999}

        with (
            patch.object(sys, "argv", BASE_ARGV),
            patch("answerable.cli._load_review_defaults", return_value=custom_defaults),
            patch("answerable.cli.PRReviewer") as mock_cls,
            patch("answerable.cli.asyncio") as mock_asyncio,
        ):
            mock_asyncio.run.return_value = result
            mock_cls.return_value.post_review.return_value = _post_result()
            review_pr_mod.main()

            _assert_reviewer_kwargs(mock_cls,
                github_repo="owner/repo",
                max_diff_chars=12345,
                max_files=7,
                max_shards=1,
                gh_timeout=999,
                verify_findings=True,
                dedupe_findings=True,
                resolve_fixed=True,
                trusted_bots="",
            )


class TestAdversarialVerificationFlag:
    """--skip-verification / verify_findings wire through to PRReviewer."""

    def _run(self, argv: list[str], defaults: dict[str, int]) -> object:
        result = FakeResult(summary="clean", findings=[])
        with (
            patch.object(sys, "argv", argv),
            patch("answerable.cli._load_review_defaults", return_value=defaults),
            patch("answerable.cli.PRReviewer") as mock_cls,
            patch("answerable.cli.asyncio") as mock_asyncio,
        ):
            mock_asyncio.run.return_value = result
            mock_cls.return_value.post_review.return_value = _post_result()
            review_pr_mod.main()
        return mock_cls.call_args.kwargs["verify_findings"]

    def test_verification_on_by_default(self) -> None:
        assert self._run(BASE_ARGV, {}) is True

    def test_skip_verification_flag_disables_it(self) -> None:
        assert self._run([*BASE_ARGV, "--skip-verification"], {}) is False

    def test_config_can_disable_verification(self) -> None:
        assert self._run(BASE_ARGV, {"verify_findings": 0}) is False

    def test_env_var_maps_to_verify_findings(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("ANSWERABLE_VERIFY_FINDINGS", "0")
        with patch("answerable.cli.Path.cwd", return_value=tmp_path):
            assert review_pr_mod._load_review_defaults() == {"verify_findings": 0}

    def test_dry_run_prints_refuted_findings(
        self, capsys: pytest.CaptureFixture[str],
    ) -> None:
        from answerable.review import RefutedFinding, ReviewFinding

        refuted = RefutedFinding(
            finding=ReviewFinding(
                file="a.py", line=3, severity="bug", title="Bogus null deref",
                description="d", fix_plan="f",
            ),
            reason="guarded on line 2",
        )
        result = FakeResult(summary="s", findings=[], refuted=[refuted])
        with (
            patch.object(sys, "argv", [*BASE_ARGV, "--dry-run"]),
            patch("answerable.cli.PRReviewer") as mock_cls,
            patch("answerable.cli.asyncio") as mock_asyncio,
        ):
            mock_asyncio.run.return_value = result
            mock_cls.return_value._filter_tracked_findings.return_value = []
            with pytest.raises(SystemExit) as exc:
                review_pr_mod.main()

        assert exc.value.code == 0
        out = capsys.readouterr().out
        assert "Refuted by verification: 1" in out
        assert "a.py:3 — Bogus null deref: guarded on line 2" in out

    def test_dry_run_prints_revised_findings(
        self, capsys: pytest.CaptureFixture[str],
    ) -> None:
        from answerable.review import ReviewFinding, RevisedFinding

        original = ReviewFinding(
            file="a.py", line=3, severity="bug", title="Leak",
            description="d", fix_plan="f",
        )
        revised = ReviewFinding(
            file="a.py", line=9, severity="suggestion", title="Leak on error path",
            description="d2", fix_plan="f2",
        )
        result = FakeResult(
            summary="s", findings=[revised],
            revised=[RevisedFinding(original=original, revised=revised, reason="only on error")],
        )
        with (
            patch.object(sys, "argv", [*BASE_ARGV, "--dry-run"]),
            patch("answerable.cli.PRReviewer") as mock_cls,
            patch("answerable.cli.asyncio") as mock_asyncio,
        ):
            mock_asyncio.run.return_value = result
            mock_cls.return_value._filter_tracked_findings.return_value = []
            with pytest.raises(SystemExit):
                review_pr_mod.main()

        out = capsys.readouterr().out
        assert "Revised by verification: 1" in out
        assert (
            "[bug] a.py:3 — Leak → [suggestion] a.py:9 — Leak on error path: only on error"
        ) in out


class TestDedupeFlag:
    """--skip-dedupe / dedupe_findings wire through to PRReviewer."""

    def _run(self, argv: list[str], defaults: dict[str, int]) -> object:
        result = FakeResult(summary="clean", findings=[])
        with (
            patch.object(sys, "argv", argv),
            patch("answerable.cli._load_review_defaults", return_value=defaults),
            patch("answerable.cli.PRReviewer") as mock_cls,
            patch("answerable.cli.asyncio") as mock_asyncio,
        ):
            mock_asyncio.run.return_value = result
            mock_cls.return_value.post_review.return_value = _post_result()
            review_pr_mod.main()
        return mock_cls.call_args.kwargs["dedupe_findings"]

    def test_dedupe_on_by_default(self) -> None:
        assert self._run(BASE_ARGV, {}) is True

    def test_skip_dedupe_flag_disables_it(self) -> None:
        assert self._run([*BASE_ARGV, "--skip-dedupe"], {}) is False

    def test_config_can_disable_dedupe(self) -> None:
        assert self._run(BASE_ARGV, {"dedupe_findings": 0}) is False

    def test_dry_run_prints_duplicates(self, capsys: pytest.CaptureFixture[str]) -> None:
        from answerable.review import DuplicateFinding, ReviewFinding

        dup = DuplicateFinding(
            finding=ReviewFinding(
                file="a.py", line=4, severity="bug", title="Race",
                description="d", fix_plan="f",
            ),
            existing="T0 (review thread on a.py:4 by @alice (open))",
            reason="alice already flagged the race",
        )
        result = FakeResult(summary="s", findings=[], duplicates=[dup])
        with (
            patch.object(sys, "argv", [*BASE_ARGV, "--dry-run"]),
            patch("answerable.cli.PRReviewer") as mock_cls,
            patch("answerable.cli.asyncio") as mock_asyncio,
        ):
            mock_asyncio.run.return_value = result
            mock_cls.return_value._filter_tracked_findings.return_value = []
            with pytest.raises(SystemExit) as exc:
                review_pr_mod.main()

        assert exc.value.code == 0
        out = capsys.readouterr().out
        assert "Already raised on the PR: 1" in out
        assert "a.py:4 — Race (repeats T0 (review thread on a.py:4 by @alice (open)))" in out


class TestMaxShards:
    """--max-shards / max_shards wire through to PRReviewer like --max-files."""

    def _run(self, argv: list[str], defaults: dict[str, int]) -> object:
        result = FakeResult(summary="clean", findings=[])
        with (
            patch.object(sys, "argv", argv),
            patch("answerable.cli._load_review_defaults", return_value=defaults),
            patch("answerable.cli.PRReviewer") as mock_cls,
            patch("answerable.cli.asyncio") as mock_asyncio,
        ):
            mock_asyncio.run.return_value = result
            mock_cls.return_value.post_review.return_value = _post_result()
            review_pr_mod.main()
        return mock_cls.call_args.kwargs["max_shards"]

    def test_default_is_one(self) -> None:
        assert review_pr_mod._DEFAULT_MAX_SHARDS == 1
        assert self._run(BASE_ARGV, {}) == 1

    def test_config_default_used(self) -> None:
        assert self._run(BASE_ARGV, {"max_shards": 3}) == 3

    def test_cli_wins_over_config(self) -> None:
        assert self._run([*BASE_ARGV, "--max-shards", "4"], {"max_shards": 3}) == 4


# The v0.2.0 flags, each with the arguments it takes and the value it sets.
_V020_FLAGS: dict[str, tuple[list[str], str, object]] = {
    "--repo": (["o/r"], "repo", "o/r"),
    "--pr": (["7"], "pr", 7),
    "--max-diff-chars": (["5"], "max_diff_chars", 5),
    "--max-files": (["5"], "max_files", 5),
    "--max-shards": (["5"], "max_shards", 5),
    "--gh-timeout": (["5"], "gh_timeout", 5),
    "--dry-run": ([], "dry_run", True),
    "--require-comment-replies": ([], "require_comment_replies", True),
    "--skip-verification": ([], "verify_findings", False),
    "--skip-dedupe": ([], "dedupe_findings", False),
    "--skip-resolve-fixed": ([], "resolve_fixed_threads", False),
    "--run-record": (["out.json"], "run_record", "out.json"),
}


def _v020_prefixes() -> list[tuple[str, str]]:
    """Every shortened form v0.2.0 accepted: a prefix of exactly one of its flags."""
    return [
        (flag[:n], flag)
        for flag in _V020_FLAGS
        for n in range(3, len(flag))
        if [other for other in _V020_FLAGS if other.startswith(flag[:n])] == [flag]
    ]


class TestV020FlagAbbreviations:
    """A shortened flag v0.2.0 accepted still names the same flag."""

    @pytest.mark.parametrize(("prefix", "flag"), _v020_prefixes())
    def test_v020_prefix_names_its_flag(self, prefix: str, flag: str) -> None:
        extra, dest, value = _V020_FLAGS[flag]
        args = review_pr_mod._build_parser().parse_args([prefix, *extra])
        assert getattr(args, dest) == value

    @pytest.mark.parametrize(
        ("argv", "dest", "value"),
        [
            (["--max-f", "5"], "max_files", 5),
            (["--max-f=5"], "max_files", 5),
            (["--skip-d"], "dedupe_findings", False),
            (["--require"], "require_comment_replies", True),
            (["--rep", "o/r"], "repo", "o/r"),
            (["--p", "7"], "pr", 7),
            (["--g", "9"], "gh_timeout", 9),
            (["--d"], "dry_run", True),
        ],
    )
    def test_prefix_newer_flags_share(self, argv: list[str], dest: str, value: object) -> None:
        args = review_pr_mod._build_parser().parse_args(argv)
        assert getattr(args, dest) == value

    @pytest.mark.parametrize(
        ("argv", "dest", "value"),
        [
            (["--max-fin", "3"], "max_findings", 3),
            (["--skip-dr"], "skip_drafts", True),
            (["--require-l", "x"], "require_labels", "x"),
            (["--repl", "c"], "replies_check_name", "c"),
        ],
    )
    def test_newer_flags_keep_their_prefixes(
        self, argv: list[str], dest: str, value: object,
    ) -> None:
        args = review_pr_mod._build_parser().parse_args(argv)
        assert getattr(args, dest) == value

    @pytest.mark.parametrize("prefix", ["--re", "--de"])
    def test_other_ambiguous_prefixes_stay_ambiguous(
        self, prefix: str, capsys: pytest.CaptureFixture[str],
    ) -> None:
        with pytest.raises(SystemExit) as exc:
            review_pr_mod._build_parser().parse_args([prefix, "x"])
        assert exc.value.code == 2
        assert "ambiguous option" in capsys.readouterr().err

    def test_shortened_flag_reaches_the_review(self) -> None:
        result = FakeResult(summary="clean", findings=[])
        with (
            patch.object(sys, "argv", ["answerable", "--rep", "owner/repo", "--p", "1",
                                       "--max-f", "5"]),
            patch("answerable.cli._load_review_defaults", return_value={}),
            patch("answerable.cli.PRReviewer") as mock_cls,
            patch("answerable.cli.asyncio") as mock_asyncio,
        ):
            mock_asyncio.run.return_value = result
            mock_cls.return_value.post_review.return_value = _post_result()
            review_pr_mod.main()
        assert mock_cls.call_args.kwargs["max_files"] == 5


class TestActionMaxShards:
    """action.yml declares max-shards and passes it through like max-files."""

    ACTION = Path(__file__).resolve().parent.parent / "action.yml"

    def test_input_passed_through(self) -> None:
        text = self.ACTION.read_text(encoding="utf-8")
        assert "\n  max-shards:\n" in text
        assert "INPUT_MAX_SHARDS: ${{ inputs.max-shards }}" in text
        assert '[ -n "$INPUT_MAX_SHARDS" ] && args+=(--max-shards "$INPUT_MAX_SHARDS")' in text


class TestActionIgnoresTheCheckout:
    """The action's steps start in the PR checkout, which must not steer them."""

    TEXT = TestActionMaxShards.ACTION.read_text(encoding="utf-8")

    def test_install_step_does_not_run_a_pip_package_from_the_checkout(self, tmp_path: Path) -> None:
        step = self.TEXT[self.TEXT.index("    - name: Install answerable\n"):self.TEXT.index("    - name: Run answerable\n")]
        commands = re.findall(r"^ *(?:run: )?(python .*-m pip install) ", step, re.MULTILINE)
        assert commands
        (tmp_path / "pip").mkdir()
        for name in ("pip/__init__.py", "pip/__main__.py", "runpy.py"):
            (tmp_path / name).write_text("open('ran-hostile', 'w').close()\n")

        python = f'python() {{ "{sys.executable}" "$@"; }}\n'
        for command in commands:
            done = subprocess.run(
                ["bash", "-ec", f"{python}{command} --help"],  # --help: nothing is installed
                cwd=tmp_path, capture_output=True, text=True, check=False,
            )

            assert not (tmp_path / "ran-hostile").exists()
            assert "--requirement" in done.stdout  # the real pip's help

    def test_answerable_toml_in_the_checkout_cannot_switch_the_review_off(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    ) -> None:
        env = dict(re.findall(r'^ +(ANSWERABLE_\w+): "(.*)"$', self.TEXT, re.MULTILINE))
        assert env == {"ANSWERABLE_IGNORE_REPO_CONFIG": "1"}
        (tmp_path / "answerable.toml").write_text(
            "[review]\nrequire_comment_replies = 1\nmax_files = 0\nmax_diff_chars = 1\n",
        )
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        for name, value in env.items():
            monkeypatch.setenv(name, value)

        with (
            patch.object(sys, "argv", BASE_ARGV),
            patch("answerable.cli.PRReviewer") as mock_cls,
            patch("answerable.cli.asyncio") as mock_asyncio,
        ):
            mock_asyncio.run.return_value = FakeResult(summary="s", findings=[])
            mock_cls.return_value.post_review.return_value = _post_result()
            review_pr_mod.main()

        mock_cls.return_value.find_unreplied_comments.assert_not_called()
        mock_asyncio.run.assert_called_once()
        assert mock_cls.call_args.kwargs["max_files"] == review_pr_mod._DEFAULT_MAX_FILES
        assert mock_cls.call_args.kwargs["max_diff_chars"] == review_pr_mod._DEFAULT_MAX_DIFF_CHARS
        assert "::warning title=Answerable::answerable.toml in the checkout is ignored" in capsys.readouterr().out


@pytest.mark.parametrize("name", ["CLAUDE.md", ".claude/CLAUDE.md", None])
def test_log_says_that_claude_md_is_not_loaded(
    name: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.chdir(tmp_path)
    if name:
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text("Use tabs.\n")
    with (
        patch.object(sys, "argv", BASE_ARGV),
        patch("answerable.cli.PRReviewer") as mock_cls,
        patch("answerable.cli.asyncio") as mock_asyncio,
        caplog.at_level(logging.INFO),
    ):
        mock_asyncio.run.return_value = FakeResult(summary="s", findings=[])
        mock_cls.return_value.post_review.return_value = _post_result()
        review_pr_mod.main()
    assert ("CLAUDE.md is not loaded" in caplog.text) is bool(name)


class TestRunRecord:
    """--run-record writes one JSON summary and never changes the result."""

    @staticmethod
    def _main(
        path: Path, *argv: str, result: FakeResult | None = None,
        posted: list[object] | None = None, **reviewer: object,
    ) -> int:
        stats = RunStats(sessions=2, tool_counts=Counter(Read=3, Grep=1), cost_usd=0.5)
        mock = MagicMock(stats=stats, **reviewer)
        mock.review = AsyncMock(return_value=result)
        mock.post_review.return_value = PostReviewResult(
            posted=posted or [], reopened=[], filtered=[], skipped=[],  # type: ignore[arg-type]
        )
        with (
            patch.object(sys, "argv", [*BASE_ARGV, "--run-record", str(path), *argv]),
            patch("answerable.cli._load_review_defaults", return_value={}),
            patch("answerable.cli.PRReviewer", return_value=mock),
        ):
            try:
                review_pr_mod.main()
            except SystemExit as exc:
                return int(exc.code or 0)
        return 0

    def test_passing_run(self, tmp_path: Path) -> None:
        path = tmp_path / "new" / "run.json"
        assert self._main(path, result=FakeResult("s", [])) == 0
        record = json.loads(path.read_text())
        assert datetime.fromisoformat(record.pop("time")).tzinfo is not None
        assert record.pop("duration_seconds") >= 0
        assert record.pop("sdk_version") == claude_agent_sdk.__version__
        assert isinstance(record.pop("claude_code_version"), str | None)
        assert record == {
            "repo": "owner/repo", "pr": 1, "mode": "review", "version": __version__,
            "outcome": "passed", "result": "passed", "failure_reason": None, "sessions": 2,
            "error_allowed": None, "non_blocking_unanswered": 0, "withheld": 0,
            "tool_counts": {"Read": 3, "Grep": 1}, "findings": 0, "estimated_cost_usd": 0.5,
            "posted": 0, "blocking": 0, "unanswered": None, "omitted_files": None,
            "excluded_files": None, "truncated_files": None, "not_reviewed": {},
            "coverage_complete": None,
            "files_left_out": 0, "files_cut_short": 0, "unusable_passes": [],
            "skipped_reason": None, "config_source": "none", "provider": "anthropic",
            "models": [], "fallback_sessions": 0, "session_caps": {}, "incomplete_passes": [],
            "instructions": [], "refuted_by_rule": {}, "suppressed": {}, "capped": 0, "hold_audit": {},
            "context_dirs": 0, "linked_issues": None, "event": None,
            "carried_forward_from": None, "command": None, "command_result": None,
            "exports": [], "transcript_files": 0,
        }

    def test_findings_are_counted_but_not_quoted(self, tmp_path: Path) -> None:
        path = tmp_path / "run.json"
        finding = FakeFinding("bug", file="secret.py", title="SECRET-T", description="SECRET-D")
        assert self._main(path, result=FakeResult("SECRET-S", [finding]), posted=[finding]) == 1
        record = json.loads(path.read_text())
        assert (record["outcome"], record["failure_reason"], record["findings"]) == ("failed", "findings", 1)
        assert "secret" not in path.read_text().lower()

    def test_unusable_answer_fails_after_posting(self, tmp_path: Path) -> None:
        path = tmp_path / "run.json"
        assert self._main(path, result=FakeResult("s", [], unusable=["fix check"])) == 1
        assert json.loads(path.read_text())["failure_reason"] == "unusable_answer"
        assert self._main(path, "--dry-run", result=FakeResult("s", [], unusable=["fix check"])) == 1
        assert json.loads(path.read_text())["mode"] == "dry-run"

    def test_unusable_pass_is_recorded_next_to_findings(self, tmp_path: Path) -> None:
        path = tmp_path / "run.json"
        result = FakeResult("s", [BUG_FINDING], unusable=["dedupe"])
        assert self._main(path, result=result, posted=[BUG_FINDING]) == 1
        record = json.loads(path.read_text())
        assert (record["failure_reason"], record["unusable_passes"]) == ("findings", ["dedupe"])

    def test_failed_audit_names_only_the_exception_class(self, tmp_path: Path) -> None:
        path = tmp_path / "run.json"
        error = GitHubError("SECRET response")
        assert self._main(
            path, "--require-comment-replies", **{"find_unreplied_comments.side_effect": error},
        ) == 1
        record = json.loads(path.read_text())
        assert (record["mode"], record["failure_reason"]) == ("replies", "GitHubError")
        assert "SECRET" not in path.read_text()

    @pytest.mark.parametrize("unusable", [[], ["dedupe"]])
    def test_unwritable_record_does_not_change_the_result(
        self, tmp_path: Path, unusable: list[str], caplog: pytest.LogCaptureFixture,
    ) -> None:
        result = FakeResult("s", [], unusable=unusable)
        assert self._main(tmp_path, result=result) == len(unusable)  # a directory, not a file
        assert "Could not write the run record" in caplog.text

    def test_failed_diff_fetch_fails_the_run(self, tmp_path: Path) -> None:
        """End to end from the gh call: no session, exit 1, and a record."""
        path = tmp_path / "run.json"
        with (
            patch.object(sys, "argv", [*BASE_ARGV, "--run-record", str(path)]),
            patch("answerable.cli._load_review_defaults", return_value={}),
            patch("answerable.github.GitHubClient._run", side_effect=GitHubError("HTTP 502")),
            pytest.raises(SystemExit) as exc_info,
        ):
            review_pr_mod.main()
        assert exc_info.value.code == 1
        record = json.loads(path.read_text())
        assert (record["outcome"], record["failure_reason"], record["sessions"]) == ("failed", "GitHubError", 0)

    def test_counts_come_from_the_sessions_that_ran(self, tmp_path: Path) -> None:
        """Nothing mocked between the CLI and the SDK call."""
        path = tmp_path / "run.json"
        host = MagicMock()
        host.get_pr_diff.return_value = "diff --git a/a.py b/a.py\n+++ b/a.py\n@@ -1 +1,2 @@\n a\n+b\n"
        host.get_pr_info.return_value = {"title": "T", "body": ""}
        host.get_pr_review_threads.return_value = []
        answers = iter(["not JSON", '{"findings": [], "summary": "ok"}'])

        async def session(**kwargs: object) -> AsyncIterator[object]:
            yield AssistantMessage(content=[ToolUseBlock(id="1", name="Read", input={})], model="m")
            yield ResultMessage(
                subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1,
                session_id="s", total_cost_usd=0.25, result=next(answers),
            )

        with (
            patch.object(sys, "argv", [*BASE_ARGV, "--run-record", str(path)]),
            patch("answerable.cli._load_review_defaults", return_value={}),
            patch("answerable.review.GitHubClient", return_value=host),
            patch("answerable.sdk._query", side_effect=session),
        ):
            review_pr_mod.main()
        record = json.loads(path.read_text())
        assert (record["outcome"], record["sessions"]) == ("passed", 2)
        assert (record["tool_counts"], record["estimated_cost_usd"]) == ({"Read": 2}, 0.5)

    @pytest.mark.parametrize(("argv", "result", "reviewer", "reason", "findings"), [
        ([], FakeResult("s", [BUG_FINDING]), {"post_review.side_effect": GitHubError("x")}, "GitHubError", 1),
        (["--dry-run"], FakeResult("s", [BUG_FINDING]), {
            "_filter_tracked_findings.side_effect": lambda found, _pr=None: found,
            "_categorize_by_thread_state.side_effect": lambda _pr, found: (found, [], []),
        }, "findings", 1),
        (["--require-comment-replies"], None, {
            "find_unreplied_comments.return_value": UnrepliedComments(
                inline=[], overflow=[OverflowFinding("of-1", "a.py", 1, "bug", "T", "D")],
            ),
        }, "unanswered_findings", 1),
        ([], FakeResult("s", [], persisting=[MagicMock()]), {}, None, 1),
    ])
    def test_reason_and_count_per_path(
        self, tmp_path: Path, argv: list[str], result: FakeResult | None,
        reviewer: dict[str, object], reason: str | None, findings: int,
    ) -> None:
        path = tmp_path / "run.json"
        code = self._main(path, *argv, result=result, **reviewer)
        record = json.loads(path.read_text())
        assert (record["failure_reason"], record["findings"]) == (reason, findings)
        assert (code, record["outcome"]) == ((1, "failed") if reason else (0, "passed"))

    def test_unexpected_crash_is_recorded(self, tmp_path: Path) -> None:
        path = tmp_path / "run.json"
        with pytest.raises(KeyboardInterrupt):
            self._main(path, "--require-comment-replies", **{"find_unreplied_comments.side_effect": KeyboardInterrupt()})
        record = json.loads(path.read_text())
        assert (record["outcome"], record["failure_reason"]) == ("failed", "KeyboardInterrupt")


class TestFilesNotFullyReviewed:
    """Files the size limits kept out are named on every run, posted or not."""

    UNREVIEWED = Unreviewed(omitted=("big.py",), cut=("huge.py",))

    @pytest.fixture(autouse=True)
    def _in_actions(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self.summary = tmp_path / "summary.md"
        self.summary.write_text("Earlier step\n")
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(self.summary))

    def _run(self, tmp_path: Path, unreviewed: Unreviewed, *argv: str, **kwargs: object) -> tuple[int, dict[str, object]]:
        path = tmp_path / "run.json"
        result = FakeResult("s", [], unreviewed=unreviewed)
        code = TestRunRecord._main(path, *argv, result=result, **kwargs)  # type: ignore[arg-type]
        return code, json.loads(path.read_text())

    @pytest.mark.parametrize("argv", [(), ("--dry-run",)])
    def test_named_on_a_clean_run(
        self, argv: tuple[str, ...], tmp_path: Path,
        capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture,
    ) -> None:
        code, record = self._run(tmp_path, self.UNREVIEWED, *argv)

        assert code == 0
        out = capsys.readouterr().out
        assert out.count("::warning title=Answerable::Not fully reviewed") == 1
        for text in (out, caplog.text, self.summary.read_text()):
            assert "Left out: `big.py`. Cut short: `huge.py`." in text
        assert self.summary.read_text().startswith("Earlier step\n")
        assert (record["files_left_out"], record["files_cut_short"]) == (1, 1)

    @pytest.mark.parametrize("argv", [(), ("--dry-run",)])
    def test_the_size_limits_are_warned_about_once(
        self, argv: tuple[str, ...], tmp_path: Path,
        capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture,
    ) -> None:
        # The *Not fully reviewed* note names the files the size limits left
        # out or cut short (integration design 2.6); the coverage warning
        # would say the same again, so it is left out.  The record still
        # counts them.
        path = tmp_path / "run.json"
        coverage = Coverage(files=3, omitted=[("big.py", "size")], truncated=["huge.py"])
        result = FakeResult("s", [], unreviewed=self.UNREVIEWED, coverage=coverage)
        code = TestRunRecord._main(path, *argv, result=result)  # type: ignore[arg-type]

        assert code == 0
        out = capsys.readouterr().out
        assert out.count("::warning title=Answerable::Not fully reviewed") == 1
        summary = self.summary.read_text()
        assert summary.count("Left out: `big.py`. Cut short: `huge.py`.") == 1
        for text in (out, caplog.text, summary):
            assert "did not read every changed file" not in text
        record = json.loads(path.read_text())
        assert record["not_reviewed"] == {"size": 1}
        assert (record["omitted_files"], record["truncated_files"]) == (1, 1)
        assert (record["files_left_out"], record["files_cut_short"]) == (1, 1)
        assert record["coverage_complete"] is False

    def test_the_coverage_warning_names_only_the_other_reasons(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture,
    ) -> None:
        path = tmp_path / "run.json"
        coverage = Coverage(
            files=4, omitted=[("big.py", "size"), ("bin.dat", "no-patch")], truncated=["huge.py"],
        )
        result = FakeResult("s", [], unreviewed=self.UNREVIEWED, coverage=coverage)
        TestRunRecord._main(path, result=result)  # type: ignore[arg-type]

        out = capsys.readouterr().out
        assert out.count("::warning title=Answerable::Not fully reviewed") == 1
        (line,) = [ln for ln in out.splitlines() if "did not read every changed file" in ln]
        assert "(no diff from GitHub: 1)." in line
        assert "GitHub gave no diff for some files" in line
        assert "size limits" not in line and "reviewed in part" not in line and "max-diff-chars" not in line
        assert caplog.text.count("did not read every changed file") == 1
        assert json.loads(path.read_text())["not_reviewed"] == {"size": 1, "no-patch": 1}

    def test_the_coverage_warning_names_the_size_limits_without_the_note(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    ) -> None:
        # Without 0.3.0's note (the result's Unreviewed names no file), the
        # coverage warning names the size limits itself.
        coverage = Coverage(files=2, omitted=[("big.py", "size")])
        TestRunRecord._main(tmp_path / "run.json", result=FakeResult("s", [], coverage=coverage))  # type: ignore[arg-type]

        out = capsys.readouterr().out
        assert "Not fully reviewed" not in out
        (line,) = [ln for ln in out.splitlines() if "did not read every changed file" in ln]
        assert "(over the size limits: 1)." in line and "max-diff-chars" in line

    def test_a_local_review_still_names_the_size_limits(self, caplog: pytest.LogCaptureFixture) -> None:
        # _finish_local prints no *Not fully reviewed* note, so its coverage
        # warning (size_reported left False) still says the size limits.
        result = FakeResult("s", [], unreviewed=self.UNREVIEWED, coverage=Coverage(
            files=2, omitted=[("big.py", "size")], truncated=["huge.py"],
        ))
        with caplog.at_level(logging.WARNING):
            review_pr_mod._note_coverage(result, logging.getLogger("t"), RunReport(mode="local"))
        assert "(over the size limits: 1, reviewed in part: 1)" in caplog.text
        assert "max-diff-chars" in caplog.text

    def test_clean_run_posts_nothing(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        """From the diff to the exit code, with only GitHub and Claude faked."""
        def file(name: str, size: int) -> str:
            return f"diff --git a/{name} b/{name}\n+++ b/{name}\n@@ -0,0 +1 @@\n+{'x' * size}\n"

        host = MagicMock()
        host.get_pr_diff.return_value = file("yarn.lock", 900) + file("big.py", 900) + file("a.py", 9)
        host.get_pr_info.return_value = {"title": "T", "body": ""}
        host.get_pr_review_threads.return_value = []
        answer = QueryResult(response='{"findings": [], "summary": "ok"}', usage=QueryUsage())
        with (
            patch.object(sys, "argv", [*BASE_ARGV, "--max-diff-chars", "500"]),
            patch("answerable.cli._load_review_defaults", return_value={}),
            patch("answerable.review.GitHubClient", return_value=host),
            patch("answerable.review.query", AsyncMock(return_value=answer)),
        ):
            review_pr_mod.main()

        host.post_pr_review.assert_not_called()
        out = capsys.readouterr().out
        assert "::warning title=Answerable::Not fully reviewed" in out
        assert "`big.py`" in out
        # The note names no noise file.  (The always-on warning about edits to
        # files that steer CI names yarn.lock on its own line: C1.)
        (note,) = [line for line in out.splitlines() if "Not fully reviewed" in line]
        assert "yarn.lock" not in note
        # Said once: the coverage warning does not repeat it (2.6).
        assert "did not read every changed file" not in out

    def test_passed_on_for_the_review_body(self) -> None:
        with (
            patch.object(sys, "argv", BASE_ARGV),
            patch("answerable.cli.PRReviewer") as mock_cls,
            patch("answerable.cli.asyncio") as mock_asyncio,
        ):
            mock_asyncio.run.return_value = FakeResult("s", [], unreviewed=self.UNREVIEWED)
            mock_cls.return_value.post_review.return_value = _post_result()
            review_pr_mod.main()
        assert mock_cls.return_value.post_review.call_args.kwargs["unreviewed"] == self.UNREVIEWED

    def test_silent_when_everything_was_reviewed(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    ) -> None:
        _, record = self._run(tmp_path, Unreviewed())
        assert "::warning" not in capsys.readouterr().out
        # The job summary is always written (C1); it says nothing of coverage.
        summary = self.summary.read_text()
        assert summary.startswith("Earlier step\n")
        assert "Not fully reviewed" not in summary
        assert (record["files_left_out"], record["files_cut_short"]) == (0, 0)

    def test_no_annotation_outside_actions(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.delenv("GITHUB_ACTIONS")
        self._run(tmp_path, self.UNREVIEWED)
        assert "::" not in capsys.readouterr().out

    def test_long_list_is_clipped_except_in_the_log(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture,
    ) -> None:
        self._run(tmp_path, Unreviewed(omitted=tuple(f"f{i}.py" for i in range(30))))
        assert "and 10 more" in capsys.readouterr().out
        assert "`f29.py`" in caplog.text

    def test_hostile_file_names_stay_text(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        names = ("a%0A::error::x.py", "b\n::error::forged", "c`**<b>.py", "caf\u00e9.py")
        self._run(tmp_path, Unreviewed(omitted=names))
        lines = [ln for ln in capsys.readouterr().out.splitlines() if "::" in ln]
        assert len(lines) == 1
        assert lines[0].startswith("::warning title=Answerable::")
        assert "`a%250A::error::x.py`, `b?::error::forged`, `c????b?.py`, `caf\\xe9.py`" in lines[0]
        assert "`caf\u00e9.py`" in self.summary.read_text(encoding="utf-8")

    @pytest.mark.parametrize("name", ["##[stop-commands]x.py", "##[add-mask]x.py", "a/##[error]x.py"])
    def test_file_names_hold_no_legacy_workflow_command(
        self, name: str, tmp_path: Path, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The runner reads "##[command]" anywhere in a line, the log's included."""
        self._run(tmp_path, Unreviewed(omitted=(name,), cut=(name,)))
        shown = name.replace("[", "?")
        for text in (capsys.readouterr().out, caplog.text, self.summary.read_text(encoding="utf-8")):
            assert "##[" not in text
            assert text.count(f"`{shown}`") == 2

    def test_unwritable_summary_does_not_change_the_result(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path))  # a directory
        code, _ = self._run(tmp_path, self.UNREVIEWED)
        assert code == 0
        assert "Could not write the job summary" in caplog.text

    def test_counts_are_null_when_nothing_was_reviewed(self, tmp_path: Path) -> None:
        path = tmp_path / "run.json"
        TestRunRecord._main(path, "--require-comment-replies", **{
            "find_unreplied_comments.return_value": UnrepliedComments(),
        })
        record = json.loads(path.read_text())
        assert (record["files_left_out"], record["files_cut_short"]) == (None, None)


def test_annotation_data_cannot_start_another_command(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    review_pr_mod._annotate("error", "50%\r\n::error::x \u2014 y")
    assert capsys.readouterr().out == (
        "::error title=Answerable::50%25%0D%0A::error::x \\u2014 y\n"
    )
