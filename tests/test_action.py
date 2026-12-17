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
from answerable.settings import SPECS, SettingSpec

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
    tmp_path: Path, env: dict[str, str] | None = None, stub: str | None = None, **inputs: str,
) -> tuple[int, list[str], str]:
    """Run the step with *inputs* (``verify_findings="true"``) and extra *env*.

    *stub* replaces the body of the ``answerable`` function, which by default
    prints its arguments one per line.
    """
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
    function = "answerable() { " + (stub or 'printf "%s\\n" "$@"') + "; }\n"
    done = subprocess.run(
        ["bash", "-c", function + _script()], env=full, capture_output=True, text=True, check=False,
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
        "profile", "min-severity", "min-confidence", "ignore-categories", "pre-existing",
        "max-findings", "agent-prompt",
        "max-diff-chars", "max-files", "max-shards", "gh-timeout",
        "config", "config-path", "job-summary",
        "model", "fallback-model", "light-model", "effort", "max-turns", "max-cost-usd",
        "session-timeout-minutes", "provider", "anthropic-base-url", "github-host",
        "allow-credentials-in-checkout", "working-directory",
        "allowed-link-domains", "sensitive-paths", "sensitive-paths-policy",
        "marker-key", "tamper-check",
        "include-paths", "exclude-paths", "gitattributes-filter",
        "skip-drafts", "skip-authors", "skip-labels", "require-labels", "base-branches",
        "review-instructions", "instructions-file", "learnings-file", "exclusions",
        "agent-guidelines", "linked-issues", "language", "linters", "context-paths",
        "context-paths-on-forks", "full-review", "review-check-name", "replies-check-name",
        "findings-file", "sarif-file", "debug-transcript-dir",
        "fail-on", "fail-on-new-findings", "observe", "on-error", "fail-on-incomplete",
        "resolvers", "answer-authors", "bot-login",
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
            if spec.cli:  # a setting only the settings file holds has no flag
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

    def test_review_mode_without_a_credential_is_left_to_answerable(self, tmp_path: Path) -> None:
        # answerable fails the run itself, after the skip rules (tests/test_cli_skip.py).
        code, args, _ = _run(tmp_path, env={"ANTHROPIC_API_KEY": ""})
        assert code == 0
        assert _flags(args) == [
            "--missing-anthropic-credential", "--mode", "review", "--config-source", "default-branch",
        ]
        assert "--missing-anthropic-credential" not in _run(tmp_path)[1]
        _, args, _ = _run(tmp_path, env={"ANTHROPIC_API_KEY": ""}, mode="replies")
        assert "--missing-anthropic-credential" not in args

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
        assert _flags(args) == ["--mode", "review", "--config-source", "local", "--config-path=ci/a.toml"]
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

    # These inputs decide whether the merge gate fails, so a line of the step
    # that drops one or misspells its flag must fail here, not in a workflow.
    def test_gate_and_noise_inputs_pass_through(self, tmp_path: Path) -> None:
        from answerable.cli import _build_parser

        code, args, out = _run(
            tmp_path, profile="quiet", min_severity="bug", min_confidence="medium", pre_existing="omit",
            max_findings="7", fail_on="bug", fail_on_new_findings="false", observe="true", on_error="warn",
            fail_on_incomplete="true", resolvers="has-reply", answer_authors="write-access",
            bot_login="my-app[bot]",
        )
        assert code == 0, out
        assert _flags(args)[4:] == [
            "--profile", "quiet", "--min-severity", "bug", "--min-confidence", "medium",
            "--pre-existing", "omit", "--max-findings", "7",
            "--fail-on", "bug", "--no-fail-on-new-findings", "--observe", "--on-error", "warn",
            "--fail-on-incomplete", "--resolvers", "has-reply", "--answer-authors", "write-access",
            "--bot-login=my-app[bot]",
        ]
        parsed = _build_parser().parse_args(args)
        assert {
            name: getattr(parsed, name) for name in (
                "profile", "min_severity", "min_confidence", "pre_existing", "max_findings", "fail_on",
                "fail_on_new_findings", "observe", "on_error", "fail_on_incomplete", "resolvers",
                "answer_authors", "bot_login",
            )
        } == {
            "profile": "quiet", "min_severity": "bug", "min_confidence": "medium", "pre_existing": "omit",
            "max_findings": 7, "fail_on": "bug", "fail_on_new_findings": False, "observe": True,
            "on_error": "warn", "fail_on_incomplete": True, "resolvers": "has-reply",
            "answer_authors": "write-access", "bot_login": "my-app[bot]",
        }

    GATE_BOOLEANS = ("fail-on-new-findings", "observe", "fail-on-incomplete")

    @pytest.mark.parametrize(("value", "prefix"), [("true", "--"), ("false", "--no-")])
    def test_gate_booleans_have_three_states(self, tmp_path: Path, value: str, prefix: str) -> None:
        code, args, out = _run(tmp_path, **{name.replace("-", "_"): value for name in self.GATE_BOOLEANS})
        assert code == 0, out
        assert _flags(args)[4:] == [prefix + name for name in self.GATE_BOOLEANS]
        _, args, _ = _run(tmp_path)
        assert not [a for a in args if a.endswith(self.GATE_BOOLEANS)]

    @pytest.mark.parametrize("name", GATE_BOOLEANS)
    @pytest.mark.parametrize("value", ["yes", "False"])
    def test_other_gate_boolean_words_are_refused(self, tmp_path: Path, name: str, value: str) -> None:
        code, _, out = _run(tmp_path, **{name.replace("-", "_"): value})
        assert code == 1
        assert f"{name} must be true, false or empty" in out


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
class TestCommandsAndMergeQueue:
    def test_pr_number_defaults_to_the_pull_request_or_the_commented_issue(self) -> None:
        assert (
            "default: ${{ github.event.pull_request.number || github.event.issue.number }}"
            in _input_block("pr-number")
        )

    def test_command_mode_needs_no_pr_and_no_credential(self, tmp_path: Path) -> None:
        code, args, _ = _run(tmp_path, env={"ANTHROPIC_API_KEY": ""}, mode="command", pr="")
        assert code == 0
        assert args[:2] == ["--repo", "o/r"]
        assert "--pr" not in args
        assert args[2:4] == ["--mode", "command"]
        assert "--missing-anthropic-credential" not in args
        assert args[-1] == f"{tmp_path}/answerable-run-command.json"

    def test_command_mode_passes_a_given_pr(self, tmp_path: Path) -> None:
        code, args, _ = _run(tmp_path, mode="command")
        assert code == 0
        assert _flags(args)[:2] == ["--mode", "command"]

    def test_merge_group_needs_no_pr_and_no_credential(self, tmp_path: Path) -> None:
        env = {"ANTHROPIC_API_KEY": "", "GITHUB_EVENT_NAME": "merge_group"}
        code, args, _ = _run(tmp_path, env=env, pr="")
        assert code == 0
        assert "--pr" not in args
        assert "--missing-anthropic-credential" not in args
        assert args[2:4] == ["--mode", "review"]

    def test_an_empty_pr_still_fails_on_other_events(self, tmp_path: Path) -> None:
        code, _, out = _run(tmp_path, env={"GITHUB_EVENT_NAME": "pull_request"}, pr="")
        assert code == 1
        assert "pr-number is empty" in out

    def test_carry_forward_and_check_name_inputs(self, tmp_path: Path) -> None:
        code, args, _ = _run(
            tmp_path, full_review="true", review_check_name="-ai review",
            replies_check_name="gate",
        )
        assert code == 0
        flags = _flags(args)
        assert "--full-review" in flags
        assert "--review-check-name=-ai review" in flags
        assert "--replies-check-name=gate" in flags
        code, args, _ = _run(tmp_path, full_review="false")
        assert "--no-full-review" in _flags(args)
        code, _, out = _run(tmp_path, full_review="yes")
        assert code == 1 and "full-review must be true, false or empty" in out


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
class TestOutputSafetyInputs:
    def test_output_safety_inputs_pass_through(self, tmp_path: Path) -> None:
        code, args, _ = _run(
            tmp_path, allowed_link_domains="docs.example.com,wiki.example.com",
            sensitive_paths="deploy/**", sensitive_paths_policy="off",
        )
        assert code == 0
        assert _flags(args)[4:] == [
            "--allowed-link-domains=docs.example.com,wiki.example.com",
            "--sensitive-paths=deploy/**", "--sensitive-paths-policy", "off",
        ]

    def test_empty_inputs_pass_nothing(self, tmp_path: Path) -> None:
        _, args, _ = _run(tmp_path)
        assert not any(a.startswith(("--allowed-link", "--sensitive")) for a in args)

    @pytest.mark.parametrize("mode", ["review", "replies"])
    def test_marker_key_goes_in_the_environment_never_on_the_command_line(
        self, tmp_path: Path, mode: str,
    ) -> None:
        key = "k3y-$(echo pwned)-0123456789"
        code, args, out = _run(
            tmp_path, stub='printf "%s\\n" "$@"; printf "KEY=%s\\n" "${ANSWERABLE_MARKER_KEY:-}"',
            mode=mode, marker_key=key,
        )
        assert code == 0
        assert f"KEY={key}" in args
        assert not any(key in a for a in args if not a.startswith("KEY="))
        assert "--marker-key" not in args
        assert "pwned" not in out.replace(key, "")

    def test_no_marker_key_leaves_the_variable_alone(self, tmp_path: Path) -> None:
        _, args, _ = _run(tmp_path, stub='printf "KEY=%s\\n" "${ANSWERABLE_MARKER_KEY-unset}"')
        assert args == ["KEY=unset"]

    def test_tamper_check_passes_through(self, tmp_path: Path) -> None:
        code, args, _ = _run(tmp_path, mode="replies", tamper_check="fail")
        assert code == 0
        assert _flags(args)[-2:] == ["--tamper-check", "fail"]


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
class TestModelAndProviderInputs:
    def test_model_controls_pass_through(self, tmp_path: Path) -> None:
        code, args, _ = _run(
            tmp_path, model="main-model", fallback_model="spare-model", light_model="light-model",
            effort="xhigh", max_turns="30", max_cost_usd="2.5", session_timeout_minutes="20",
        )
        assert code == 0
        assert _flags(args)[4:] == [
            "--model=main-model", "--fallback-model=spare-model", "--light-model=light-model",
            "--effort", "xhigh", "--max-turns", "30", "--max-cost-usd", "2.5",
            "--session-timeout-minutes", "20",
        ]

    def test_values_stay_one_argument(self, tmp_path: Path) -> None:
        # answerable validates the value; bash must not split or expand it.
        _, args, _ = _run(tmp_path, model="a b $(id) `id` --help")
        assert _flags(args)[4:] == ["--model=a b $(id) `id` --help"]

    @pytest.mark.parametrize("provider", ["bedrock", "vertex", "foundry"])
    def test_other_providers_need_no_anthropic_credential(self, tmp_path: Path, provider: str) -> None:
        code, args, _ = _run(tmp_path, env={"ANTHROPIC_API_KEY": ""}, provider=provider, model="m")
        assert code == 0
        assert _flags(args)[4:] == ["--model=m", "--provider", provider]

    def test_provider_from_the_environment(self, tmp_path: Path) -> None:
        code, args, _ = _run(tmp_path, env={"ANTHROPIC_API_KEY": "", "ANSWERABLE_PROVIDER": "vertex"})
        assert code == 0
        assert "--provider" not in args  # answerable reads the variable itself

    def test_anthropic_still_needs_a_credential(self, tmp_path: Path) -> None:
        code, args, _ = _run(tmp_path, env={"ANTHROPIC_API_KEY": ""}, provider="anthropic")
        assert code == 0
        assert "--missing-anthropic-credential" in args

    def test_unknown_provider(self, tmp_path: Path) -> None:
        code, args, out = _run(tmp_path, provider="openai")
        assert code == 1
        assert "provider must be anthropic, bedrock, vertex, foundry or empty" in out
        assert "--repo" not in args

    def test_a_gateway_token_replaces_the_api_key(self, tmp_path: Path) -> None:
        env = {"ANTHROPIC_API_KEY": "", "ANTHROPIC_AUTH_TOKEN": "t"}
        code, args, _ = _run(tmp_path, env=env, anthropic_base_url="https://gw.example.com")
        assert code == 0
        assert _flags(args)[4:] == ["--anthropic-base-url=https://gw.example.com"]
        code, _, _ = _run(tmp_path, env={**env, "ANSWERABLE_ANTHROPIC_BASE_URL": "https://gw.example.com"})
        assert code == 0

    def test_a_gateway_token_alone_is_not_enough(self, tmp_path: Path) -> None:
        _, args, _ = _run(tmp_path, env={"ANTHROPIC_API_KEY": "", "ANTHROPIC_AUTH_TOKEN": "t"})
        assert "--missing-anthropic-credential" in args
        _, args, _ = _run(tmp_path, env={"ANTHROPIC_API_KEY": ""}, anthropic_base_url="https://gw.example.com")
        assert "--missing-anthropic-credential" in args

    def test_scope_and_skip_inputs(self, tmp_path: Path) -> None:
        code, args, _ = _run(
            tmp_path, include_paths="src/**", exclude_paths="docs/**,*.md",
            gitattributes_filter="generated", skip_drafts="true", skip_authors="dependabot[bot], web-flow",
            skip_labels="wip", require_labels="review", base_branches="main",
        )
        assert code == 0
        assert _flags(args)[4:] == [
            "--include-paths=src/**", "--exclude-paths=docs/**,*.md",
            "--gitattributes-filter", "generated", "--skip-drafts",
            "--skip-authors=dependabot[bot], web-flow", "--skip-labels=wip",
            "--require-labels=review", "--base-branches=main",
        ]
        assert "--no-skip-drafts" in _run(tmp_path, skip_drafts="false")[1]
        code, _, out = _run(tmp_path, skip_drafts="yes")
        assert code == 1 and "must be true, false or empty" in out

    def test_allow_credentials_in_checkout(self, tmp_path: Path) -> None:
        assert "--allow-credentials-in-checkout" in _run(tmp_path, allow_credentials_in_checkout="true")[1]
        assert "--no-allow-credentials-in-checkout" in _run(tmp_path, allow_credentials_in_checkout="false")[1]
        _, args, _ = _run(tmp_path)
        assert not {"--allow-credentials-in-checkout", "--no-allow-credentials-in-checkout"} & set(args)
        code, _, out = _run(tmp_path, allow_credentials_in_checkout="yes")
        assert code == 1 and "must be true, false or empty" in out

    def test_exports(self, tmp_path: Path) -> None:
        code, args, _ = _run(
            tmp_path, findings_file="/tmp/a b.json", sarif_file="-x.sarif",
            debug_transcript_dir="/tmp/t",
        )
        assert code == 0
        assert _flags(args)[4:] == [
            "--findings-file=/tmp/a b.json", "--sarif-file=-x.sarif", "--debug-transcript-dir=/tmp/t",
        ]
        _, args, _ = _run(tmp_path)
        assert not [a for a in args if a.startswith(("--findings-file", "--sarif-file", "--debug-transcript"))]


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
class TestGitHubHost:
    STUB = 'printf "%s\\n" "GH_HOST=$GH_HOST" "GHE=${GH_ENTERPRISE_TOKEN-unset}" "$@"'

    def _host(self, tmp_path: Path, env: dict[str, str] | None = None, **inputs: str) -> tuple[str, str, list[str]]:
        code, lines, out = _run(tmp_path, env={"GH_TOKEN": "tok", **(env or {})}, stub=self.STUB, **inputs)
        assert code == 0, out
        return lines[0].removeprefix("GH_HOST="), lines[1].removeprefix("GHE="), lines[2:]

    def test_github_com_by_default(self, tmp_path: Path) -> None:
        assert self._host(tmp_path)[:2] == ("github.com", "unset")
        assert self._host(tmp_path, {"GITHUB_SERVER_URL": "https://github.com"})[:2] == ("github.com", "unset")

    def test_enterprise_server_from_the_server_url(self, tmp_path: Path) -> None:
        host, token, args = self._host(tmp_path, {"GITHUB_SERVER_URL": "https://ghe.example.com"})
        assert (host, token) == ("ghe.example.com", "tok")
        assert "--github-host" not in args

    def test_ghe_com_uses_gh_token(self, tmp_path: Path) -> None:
        assert self._host(tmp_path, {"GITHUB_SERVER_URL": "https://octo.ghe.com"})[:2] == ("octo.ghe.com", "unset")

    def test_the_input_wins(self, tmp_path: Path) -> None:
        host, token, args = self._host(
            tmp_path, {"GITHUB_SERVER_URL": "https://github.com"}, github_host="ghe.example.com:8443",
        )
        assert (host, token) == ("ghe.example.com:8443", "tok")
        assert _flags(args)[4:] == ["--github-host=ghe.example.com:8443"]

    def test_an_enterprise_token_already_set_is_kept(self, tmp_path: Path) -> None:
        env = {"GITHUB_SERVER_URL": "https://ghe.example.com", "GH_ENTERPRISE_TOKEN": "own"}
        assert self._host(tmp_path, env)[1] == "own"

    def test_no_token_is_not_an_error(self, tmp_path: Path) -> None:
        code, lines, _ = _run(tmp_path, env={"GITHUB_SERVER_URL": "https://ghe.example.com"}, stub=self.STUB)
        assert code == 0
        assert lines[1] == "GHE="


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
class TestWorkingDirectory:
    STUB = 'printf "%s\\n" "PWD=$PWD"'

    def test_runs_in_it(self, tmp_path: Path) -> None:
        (tmp_path / "pr").mkdir()
        code, lines, _ = _run(tmp_path, stub=self.STUB, working_directory=str(tmp_path / "pr"))
        assert code == 0
        assert lines == [f"PWD={tmp_path / 'pr'}"]

    def test_a_missing_directory_fails(self, tmp_path: Path) -> None:
        code, lines, out = _run(tmp_path, stub=self.STUB, working_directory=str(tmp_path / "missing"))
        assert code == 1
        assert "working-directory is not a directory" in out
        assert not lines or not lines[-1].startswith("PWD=")

    def test_it_is_not_a_setting(self, tmp_path: Path) -> None:
        (tmp_path / "pr").mkdir()
        _, args, _ = _run(tmp_path, working_directory=str(tmp_path / "pr"))
        assert not [a for a in args if "working" in a]

    def test_the_run_record_stays_in_the_runner_temp(self, tmp_path: Path) -> None:
        (tmp_path / "pr").mkdir()
        _, args, _ = _run(tmp_path, working_directory=str(tmp_path / "pr"))
        assert args[-1] == f"{tmp_path}/answerable-run-review.json"


class TestReproducibleInstall:
    CONSTRAINTS = ACTION.parent / "constraints.txt"

    def _pins(self) -> dict[str, str]:
        pins: dict[str, str] = {}
        for line in self.CONSTRAINTS.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            match = re.fullmatch(r"([A-Za-z0-9][A-Za-z0-9._-]*)==([0-9][A-Za-z0-9.+!-]*)", line)
            assert match, line
            name = re.sub(r"[-_.]+", "-", match.group(1)).lower()
            assert name not in pins, f"{name} pinned twice"
            pins[name] = match.group(2)
        return pins

    def test_the_install_step_uses_the_constraints(self) -> None:
        assert 'python -I -m pip install --quiet --constraint "${{ github.action_path }}/constraints.txt" ' in TEXT

    def test_every_line_is_an_exact_pin(self) -> None:
        assert len(self._pins()) > 5

    def test_the_sdk_pin_is_in_the_supported_range(self) -> None:
        from packaging.requirements import Requirement

        pyproject = (ACTION.parent / "pyproject.toml").read_text(encoding="utf-8")
        spec = re.search(r'"(claude-agent-sdk[^"]*)"', pyproject)
        assert spec
        requirement = Requirement(spec.group(1))
        assert requirement.specifier.contains(self._pins()["claude-agent-sdk"])

    def test_the_constraints_ship_with_the_action(self) -> None:
        # The action installs from its own directory, so the file must not be ignored.
        ignored = subprocess.run(
            ["git", "check-ignore", "-q", str(self.CONSTRAINTS)], cwd=ACTION.parent, check=False,
        )
        assert ignored.returncode != 0

    def test_every_action_it_runs_is_pinned_to_a_commit(self) -> None:
        # A moving tag would change what runs in the job, before the step
        # that holds the secrets, with each release of that action.
        uses = re.findall(r"^ *(?:- )?uses: (\S+)", TEXT, re.MULTILINE)
        assert uses
        for ref in uses:
            assert re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", ref), ref

    @staticmethod
    def _install_commands() -> list[str]:
        """The commands of the step that installs answerable."""
        step = TEXT[TEXT.index("    - name: Install answerable\n"):TEXT.index("    - name: Run answerable\n")]
        block = step[step.index("      run: |\n") + len("      run: |\n"):]
        return [line.strip() for line in block.splitlines() if line.strip()]

    def test_the_reviewer_is_built_with_the_pinned_backend(self) -> None:
        # pip applies --constraint to what it installs but not to an isolated
        # build environment, which takes the newest setuptools on every run.
        import tomllib

        from packaging.requirements import Requirement

        commands = self._install_commands()
        constraint = '--constraint "${{ github.action_path }}/constraints.txt"'
        assert commands
        assert all(c.startswith("python -I -m pip install ") and constraint in c for c in commands)
        *first, build = commands
        assert build.endswith(' "${{ github.action_path }}"')
        assert "--no-build-isolation" in build.split()
        pyproject = tomllib.loads((ACTION.parent / "pyproject.toml").read_text(encoding="utf-8"))
        pins = self._pins()
        for text in pyproject["build-system"]["requires"]:
            requirement = Requirement(text)
            name = re.sub(r"[-_.]+", "-", requirement.name).lower()
            assert name in pins, f"{name} is not pinned"
            assert requirement.specifier.contains(pins[name]), name
            assert any(c.split()[-1] == requirement.name for c in first), f"{name} is not installed first"

    def test_every_package_a_runner_needs_is_pinned(self) -> None:
        # mcp needs pywin32 on Windows only: a package a marker brings in on
        # one runner must be pinned too.
        from importlib import metadata

        from packaging.markers import default_environment
        from packaging.requirements import Requirement

        pins = self._pins()
        runners = [
            {"sys_platform": platform, "platform_system": system, "os_name": os_name,
             "python_version": f"3.{minor}", "python_full_version": f"3.{minor}.0", "extra": ""}
            for platform, system, os_name in (("linux", "Linux", "posix"), ("darwin", "Darwin", "posix"),
                                              ("win32", "Windows", "nt"))
            for minor in range(11, 16)
        ]
        checked = 0
        for name, version in pins.items():
            try:
                dist = metadata.distribution(name)
            except metadata.PackageNotFoundError:
                continue
            if dist.version != version:
                continue  # only the pinned release's own metadata says what it needs
            checked += 1
            for text in dist.requires or []:
                requirement = Requirement(text)
                needed = re.sub(r"[-_.]+", "-", requirement.name).lower()
                for runner in runners:
                    environment = {**default_environment(), **runner}
                    if requirement.marker is None or requirement.marker.evaluate(environment):
                        assert needed in pins, f"{name} needs {needed} on {runner['sys_platform']}"
        if not checked:
            pytest.skip("no pinned package is installed at its pinned version")


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
class TestTeamInputs:
    def test_free_text_stays_one_value_even_with_a_leading_dash(self, tmp_path: Path) -> None:
        code, args, _ = _run(
            tmp_path, review_instructions="-x is a flag-looking line",
            instructions_file="docs/R.md", learnings_file="off", exclusions="-v",
            language="Japanese", linters="--fix-free linters",
        )
        assert code == 0
        assert _flags(args)[4:] == [
            "--review-instructions=-x is a flag-looking line", "--instructions-file=docs/R.md",
            "--learnings-file=off", "--exclusions=-v", "--language=Japanese",
            "--linters=--fix-free linters",
        ]

    def test_multi_line_text_is_one_argument(self, tmp_path: Path) -> None:
        code, lines, _ = _run(
            tmp_path, stub='printf "%q\\n" "$@"',
            review_instructions="Line one.\n- [x] Line two.", exclusions="[a1] One\n[b2] Two",
        )
        assert code == 0
        assert "$'--review-instructions=Line one.\\n- [x] Line two.'" in lines
        assert "$'--exclusions=[a1] One\\n[b2] Two'" in lines

    def test_choices_and_context_paths(self, tmp_path: Path) -> None:
        code, args, _ = _run(
            tmp_path, agent_guidelines="default-branch", linked_issues="on",
            context_paths="/opt/lib, /srv/shared", context_paths_on_forks="true",
        )
        assert code == 0
        assert _flags(args)[4:] == [
            "--agent-guidelines", "default-branch", "--linked-issues", "on",
            "--context-paths=/opt/lib, /srv/shared", "--context-paths-on-forks",
        ]
        assert "--no-context-paths-on-forks" in _run(tmp_path, context_paths_on_forks="false")[1]
        code, _, out = _run(tmp_path, context_paths_on_forks="yes")
        assert code == 1 and "must be true, false or empty" in out

    # argparse reads a separate word that starts with '-' as an option, so
    # `skip-labels: -skip-ai` passed as two words would exit 2 on every run.
    FREE_FORM = tuple(s for s in SPECS if s.input and s.type in ("str", "list", "rules") and s.input != "marker-key")

    @pytest.mark.parametrize("spec", FREE_FORM, ids=[s.input for s in FREE_FORM])
    def test_a_value_with_a_leading_dash_reaches_the_cli_as_the_value(self, tmp_path: Path, spec: SettingSpec) -> None:
        from answerable.cli import _build_parser

        code, args, out = _run(tmp_path, **{spec.input.replace("-", "_"): "-skip-ai"})
        assert code == 0, out
        assert getattr(_build_parser().parse_args(args), spec.name) == "-skip-ai"

    def test_empty_team_inputs_pass_nothing(self, tmp_path: Path) -> None:
        _, args, _ = _run(tmp_path)
        assert not [a for a in args if a.startswith((
            "--review-instructions", "--instructions-file", "--learnings-file", "--exclusions",
            "--agent-guidelines", "--linked-issues", "--language", "--linters", "--context-paths",
            "--no-context-paths",
        ))]
