"""The CLI's side of output safety: reviewed-sha, checkout and sensitive-path warnings, safe logs."""

from __future__ import annotations

import logging
import sys
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from answerable import cli
from answerable.review import PostReviewResult
from answerable.sanitize import SafeLogFormatter

SHA = "e" * 40
ARGV = ["answerable", "--repo", "owner/repo", "--pr", "1"]
WORKFLOW_DIFF = """\
diff --git a/.github/workflows/ci.yml b/.github/workflows/ci.yml
--- a/.github/workflows/ci.yml
+++ b/.github/workflows/ci.yml
@@ -1 +1,2 @@
 name: ci
+on: push
diff --git a/deploy/values.yaml b/deploy/values.yaml
--- a/deploy/values.yaml
+++ b/deploy/values.yaml
@@ -1 +1,2 @@
 a: 1
+b: 2
"""


@dataclass
class Finding:
    severity: str = "bug"
    file: str = "a.py"
    line: int = 1
    title: str = "T"
    description: str = "D"


@dataclass
class Result:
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
    head_sha: object = None
    checkout: str = "unchecked"
    listed_paths: frozenset[str] = frozenset()


def _run(result: Result, argv: list[str] | None = None) -> MagicMock:
    """Run the CLI on *result*; returns the PRReviewer mock."""
    with (
        patch.object(sys, "argv", argv or ARGV),
        patch("answerable.cli.PRReviewer") as mock_cls,
        patch("answerable.cli.asyncio") as mock_asyncio,
    ):
        mock_asyncio.run.return_value = result
        mock_cls.return_value.output_policy.rewritten = 0
        mock_cls.return_value.post_review.return_value = PostReviewResult(
            posted=[], reopened=[], filtered=[], skipped=[],
        )
        _main()
    return mock_cls


def _main() -> None:
    """Run the CLI; a passing run returns, any other exits."""
    try:
        cli.main()
    except SystemExit as exc:
        assert exc.code in (None, 0, 1)


@pytest.fixture
def outputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "out.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(path))
    return path


@pytest.fixture
def summary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(path))
    return path


def _output(path: Path, name: str) -> str:
    for line in path.read_text().splitlines():
        key, _, value = line.partition("=")
        if key == name:
            return value
    raise AssertionError(name)


def test_reviewed_sha_is_the_commit_the_review_read(outputs: Path) -> None:
    mock_cls = _run(Result(head_sha=SHA))
    assert _output(outputs, "reviewed-sha") == SHA
    assert mock_cls.return_value.post_review.call_args.kwargs["head_sha"] == SHA


@pytest.mark.parametrize("head", [None, "not-a-sha", MagicMock()])
def test_reviewed_sha_is_empty_when_unknown(outputs: Path, head: object) -> None:
    mock_cls = _run(Result(head_sha=head))
    assert _output(outputs, "reviewed-sha") == ""
    assert mock_cls.return_value.post_review.call_args.kwargs["head_sha"] is None


def test_the_checkout_is_given_to_the_reviewer() -> None:
    mock_cls = _run(Result())
    assert mock_cls.call_args.kwargs["checkout"] == cli._session_root()


@pytest.mark.parametrize("state", ["other", "unknown"])
def test_a_checkout_of_other_code_warns_once(
    state: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    _run(Result(checkout=state))
    warnings = [line for line in capsys.readouterr().out.splitlines()
                if line.startswith("::warning") and "head commit" in line]
    assert len(warnings) == 1
    assert "fix check was skipped" in warnings[0]


@pytest.mark.parametrize("state", ["head", "merge", "unchecked"])
def test_a_checkout_of_the_head_does_not_warn(
    state: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    _run(Result(checkout=state))
    assert "head commit" not in capsys.readouterr().out


def test_sensitive_paths_are_flagged_once(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], summary: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    with caplog.at_level(logging.WARNING):
        _run(Result(diff=WORKFLOW_DIFF))
    warnings = [line for line in capsys.readouterr().out.splitlines() if "sensitive path" in line]
    assert len(warnings) == 1
    assert ".github/workflows/ci.yml" in warnings[0]
    assert "deploy/values.yaml" not in warnings[0]
    assert "`.github/workflows/ci.yml`" in summary.read_text()
    assert any("sensitive path" in r.getMessage() for r in caplog.records)


def test_sensitive_paths_setting_adds_paths(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    _run(Result(diff=WORKFLOW_DIFF), [*ARGV, "--sensitive-paths", "deploy/**"])
    (warning,) = [line for line in capsys.readouterr().out.splitlines() if "sensitive path" in line]
    assert "2 sensitive path(s)" in warning
    assert "deploy/values.yaml" in warning


def test_sensitive_paths_policy_off_says_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    _run(Result(diff=WORKFLOW_DIFF), [*ARGV, "--sensitive-paths-policy", "off"])
    assert "sensitive path" not in capsys.readouterr().out


def test_sensitive_path_names_cannot_forge_commands(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    diff = "--- a/x/CODEOWNERS\n+++ b/x/CODEOWNERS\n--- a/a\n+++ b/%0A::error::forged/CODEOWNERS\n"
    _run(Result(diff=diff))
    lines = capsys.readouterr().out.splitlines()
    assert not any(line.startswith("::error::forged") for line in lines)


# Files git writes no "---"/"+++" lines for: a mode-only change, a new
# binary file, a changed binary lockfile.
HUNKLESS_DIFF = """\
diff --git a/.github/actions/run/entry.sh b/.github/actions/run/entry.sh
old mode 100644
new mode 100755
diff --git a/.github/actions/run/tool b/.github/actions/run/tool
new file mode 100644
index 0000000..e899662
Binary files /dev/null and b/.github/actions/run/tool differ
diff --git a/bun.lockb b/bun.lockb
index b51ee0e..c4853ad 100644
Binary files a/bun.lockb and b/bun.lockb differ
"""


def test_sensitive_files_without_hunks_are_flagged(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], summary: Path,
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    _run(Result(diff=HUNKLESS_DIFF))
    (warning,) = [line for line in capsys.readouterr().out.splitlines() if "sensitive path" in line]
    assert "3 sensitive path(s)" in warning
    for path in (".github/actions/run/entry.sh", ".github/actions/run/tool", "bun.lockb"):
        assert path in warning
        assert f"`{path}`" in summary.read_text()


# The diff the 406 fallback builds names only the file that had a patch.
BUILT_DIFF = """\
diff --git a/src/a.py b/src/a.py
--- a/src/a.py
+++ b/src/a.py
@@ -1 +1,2 @@
 a
+b
"""
LISTED = frozenset({
    "src/a.py", "package-lock.json", ".github/workflows/deploy.yml", "answerable.toml",
})


@pytest.mark.parametrize("diff", [BUILT_DIFF, ""])
def test_sensitive_files_the_built_diff_left_out_are_flagged(
    diff: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], summary: Path,
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    _run(Result(diff=diff, listed_paths=LISTED))
    (warning,) = [line for line in capsys.readouterr().out.splitlines() if "sensitive path" in line]
    assert "3 sensitive path(s)" in warning
    for path in ("package-lock.json", ".github/workflows/deploy.yml", "answerable.toml"):
        assert path in warning
        assert f"`{path}`" in summary.read_text()
    assert "src/a.py" not in warning


def test_listed_sensitive_path_names_cannot_forge_commands(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    # The 406 fallback leaves a file with such a name out of the diff (file-name).
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    _run(Result(diff="", listed_paths=frozenset({"x\n::error::forged/CODEOWNERS"})))
    lines = capsys.readouterr().out.splitlines()
    assert any("sensitive path" in line for line in lines)
    assert not any(line.startswith("::error::forged") for line in lines)


def test_quoted_sensitive_path_names_cannot_forge_commands(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    name = '"b/x\\n::error::forged/CODEOWNERS"'
    diff = f'diff --git "a/x\\n::error::forged/CODEOWNERS" {name}\nnew file mode 100644\n'
    _run(Result(diff=diff))
    lines = capsys.readouterr().out.splitlines()
    assert any("sensitive path" in line for line in lines)
    assert not any(line.startswith("::error::forged") for line in lines)


def test_rewritten_count_is_reported(summary: Path) -> None:
    with (
        patch.object(sys, "argv", ARGV),
        patch("answerable.cli.PRReviewer") as mock_cls,
        patch("answerable.cli.asyncio") as mock_asyncio,
    ):
        mock_asyncio.run.return_value = Result()
        mock_cls.return_value.output_policy.rewritten = 3
        mock_cls.return_value.post_review.return_value = PostReviewResult(
            posted=[], reopened=[], filtered=[], skipped=[],
        )
        _main()
    assert "Model text rewritten for safety" in summary.read_text()


def test_dry_run_output_cannot_forge_commands(capsys: pytest.CaptureFixture[str]) -> None:
    result = Result(
        summary="fine\n::error::forged &lt;b&gt;",
        findings=[Finding(title="::warning::also forged", description="##[error]x")],
    )
    with (
        patch.object(sys, "argv", [*ARGV, "--dry-run"]),
        patch("answerable.cli.PRReviewer") as mock_cls,
        patch("answerable.cli.asyncio") as mock_asyncio,
    ):
        mock_asyncio.run.return_value = result
        mock_cls.return_value._filter_tracked_findings.return_value = []
        mock_cls.return_value.output_policy.rewritten = 0
        with pytest.raises(SystemExit):
            cli.main()
    out = capsys.readouterr().out
    assert not any(line.lstrip().startswith("::") for line in out.splitlines())
    assert "##[" not in out
    assert "<b>" in out  # entities are decoded for reading


def test_failed_post_fallback_output_is_safe(capsys: pytest.CaptureFixture[str]) -> None:
    result = Result(summary="::error::forged", findings=[Finding(description="x\n::error::y")])
    with (
        patch.object(sys, "argv", ARGV),
        patch("answerable.cli.PRReviewer") as mock_cls,
        patch("answerable.cli.asyncio") as mock_asyncio,
    ):
        mock_asyncio.run.return_value = result
        mock_cls.return_value.output_policy.rewritten = 0
        mock_cls.return_value.post_review.side_effect = RuntimeError("down")
        with pytest.raises(SystemExit):
            cli.main()
    out = capsys.readouterr().out
    assert not any(line.lstrip().startswith("::") for line in out.splitlines())


def test_logging_goes_through_the_safe_formatter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(logging.root, "handlers", [])
    cli._configure_logging()
    (handler,) = logging.root.handlers
    assert isinstance(handler.formatter, SafeLogFormatter)
