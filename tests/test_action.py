"""action.yml: inputs, outputs, and the bash step that maps inputs to flags.

The step's script is run for real with bash, with ``answerable`` replaced by
a function that prints the arguments it was given.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from answerable.report import RunReport
from answerable.settings import SPECS

ACTION = Path(__file__).resolve().parent.parent / "action.yml"
TEXT = ACTION.read_text(encoding="utf-8")


def _script() -> str:
    """The run: block of the step that calls answerable."""
    step = TEXT[TEXT.index("    - name: Run answerable\n"):]
    block = step[step.index("      run: |\n") + len("      run: |\n"):]
    return "".join(line[8:] if line.strip() else "\n" for line in block.splitlines(keepends=True))


def _input_block(name: str) -> str:
    """The YAML block declaring input or output *name*."""
    start = TEXT.index(f"\n  {name}:\n") + 1
    end = re.compile(r"\n  \S").search(TEXT, start + 1)
    return TEXT[start: end.start() if end else len(TEXT)]


def _run(
    tmp_path: Path, env: dict[str, str] | None = None, **inputs: str,
) -> tuple[int, list[str], str]:
    """Run the step with *inputs* (``verify_findings="true"``) and extra *env*."""
    full = {
        "PATH": "/usr/bin:/bin",
        "RUNNER_TEMP": str(tmp_path),
        "ANTHROPIC_API_KEY": "k",
        "CLAUDE_CODE_OAUTH_TOKEN": "",
        "INPUT_REPO": "o/r",
        "INPUT_PR": "5",
        "INPUT_MODE": "review",
    }
    for name in re.findall(r"^        (INPUT_\w+): ", TEXT, re.MULTILINE):
        full.setdefault(name, "")
    full.update({"INPUT_" + k.upper(): v for k, v in inputs.items()})
    full.update(env or {})
    stub = 'answerable() { printf "%s\\n" "$@"; }\n'
    done = subprocess.run(
        ["bash", "-c", stub + _script()], env=full, capture_output=True, text=True, check=False,
    )
    return done.returncode, done.stdout.splitlines(), done.stdout + done.stderr


def _flags(args: list[str]) -> list[str]:
    """*args* without the leading --repo/--pr and the trailing --run-record."""
    assert args[:4] == ["--repo", "o/r", "--pr", "5"]
    assert args[-2] == "--run-record"
    return args[4:-2]


class TestDeclarations:
    @pytest.mark.parametrize("name", [
        "dry-run", "verify-findings", "dedupe-findings", "resolve-fixed-threads",
        "max-diff-chars", "max-files", "max-shards", "gh-timeout",
        "config", "config-path", "job-summary",
    ])
    def test_inputs_default_to_empty(self, name: str) -> None:
        assert re.search(r'^    default: ""$', _input_block(name), re.MULTILINE)

    def test_every_report_output_is_declared(self) -> None:
        report = RunReport()
        report.finish(0)
        for name in report.outputs():
            assert f"value: ${{{{ steps.answerable.outputs.{name} }}}}" in _input_block(name), name
        assert "\n      id: answerable\n" in TEXT

    def test_reference_lists_every_setting_and_output(self) -> None:
        ref = (ACTION.parent / "docs" / "REFERENCE.md").read_text(encoding="utf-8")
        for spec in SPECS:
            assert f"| `{spec.name}` |" in ref, spec.name
            assert f"`{spec.flag}`" in ref, spec.flag
            if spec.input:
                assert f"`{spec.input}`" in ref, spec.input
        report = RunReport()
        report.finish(0)
        for name in report.outputs():
            assert f"`{name}`" in ref, name

    def test_every_setting_input_has_an_env_line(self) -> None:
        for spec in SPECS:
            if spec.input:
                env = "INPUT_" + spec.input.upper().replace("-", "_")
                assert f"        {env}: ${{{{ inputs.{spec.input} }}}}\n" in TEXT


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
class TestMapping:
    def test_defaults_pass_an_explicit_mode_and_the_default_branch_source(self, tmp_path: Path) -> None:
        code, args, _ = _run(tmp_path)
        assert code == 0
        assert _flags(args) == ["--mode", "review", "--config-source", "default-branch"]
        assert args[-1] == f"{tmp_path}/answerable-run-review.json"

    def test_replies_mode_needs_no_credential(self, tmp_path: Path) -> None:
        code, args, _ = _run(tmp_path, env={"ANTHROPIC_API_KEY": ""}, mode="replies")
        assert code == 0
        assert _flags(args)[:2] == ["--mode", "replies"]
        assert "--require-comment-replies" not in args
        assert args[-1] == f"{tmp_path}/answerable-run-replies.json"

    def test_review_mode_needs_a_credential(self, tmp_path: Path) -> None:
        code, args, out = _run(tmp_path, env={"ANTHROPIC_API_KEY": ""})
        assert code == 1
        assert "mode 'review' needs anthropic-api-key or claude-code-oauth-token" in out
        assert "--repo" not in args

    def test_unknown_mode(self, tmp_path: Path) -> None:
        code, _, out = _run(tmp_path, mode="comment")
        assert code == 1
        assert "unknown mode" in out

    @pytest.mark.parametrize(("value", "prefix"), [("true", "--"), ("false", "--no-")])
    def test_booleans_have_three_states(self, tmp_path: Path, value: str, prefix: str) -> None:
        names = ("verify-findings", "dedupe-findings", "resolve-fixed-threads", "job-summary")
        code, args, _ = _run(tmp_path, **{name.replace("-", "_"): value for name in names})
        assert code == 0
        assert _flags(args)[4:] == [prefix + name for name in names]

    def test_empty_booleans_pass_no_flag(self, tmp_path: Path) -> None:
        _, args, _ = _run(tmp_path)
        assert not [a for a in args if a.endswith(("findings", "threads", "summary"))]

    @pytest.mark.parametrize("name", [
        "verify_findings", "dedupe_findings", "resolve_fixed_threads", "job_summary", "dry_run",
    ])
    def test_other_boolean_words_are_refused(self, tmp_path: Path, name: str) -> None:
        code, _, out = _run(tmp_path, **{name: "yes"})
        assert code == 1
        assert "must be true, false or empty" in out

    def test_dry_run(self, tmp_path: Path) -> None:
        assert "--dry-run" in _run(tmp_path, dry_run="true")[1]
        assert "--dry-run" not in _run(tmp_path, dry_run="false")[1]

    def test_config_off_and_path(self, tmp_path: Path) -> None:
        _, args, _ = _run(tmp_path, config="off", config_path="ci/a.toml")
        assert _flags(args) == ["--mode", "review", "--config-source", "local", "--config-path", "ci/a.toml"]
        _, args, _ = _run(tmp_path, config="default-branch")
        assert _flags(args)[2:] == ["--config-source", "default-branch"]
        code, _, out = _run(tmp_path, config="head")
        assert code == 1
        assert "config must be default-branch, off or empty" in out

    def test_numbers_pass_through(self, tmp_path: Path) -> None:
        _, args, _ = _run(tmp_path, max_files="3", max_shards="2", gh_timeout="9", max_diff_chars="100")
        assert _flags(args)[4:] == [
            "--max-diff-chars", "100", "--max-files", "3", "--max-shards", "2", "--gh-timeout", "9",
        ]

    def test_empty_pr_fails(self, tmp_path: Path) -> None:
        code, _, out = _run(tmp_path, pr="")
        assert code == 1
        assert "pr-number is empty" in out
