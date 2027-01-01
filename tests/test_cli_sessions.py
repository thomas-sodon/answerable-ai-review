"""The CLI's checks before any Claude session, and how caps end a run.

The credential check (S9), the provider and model setup check, a cap in the
review (exit 1) and a cap in a later pass (a warning).  The reviewer is mocked.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from answerable import cli
from answerable.caps import SessionCapError
from answerable.github import BranchHead
from answerable.review import PostReviewResult, ReviewFinding, ReviewResult, UnrepliedComments
from answerable.sdk import RunStats

BASE_ARGV = ["answerable", "--repo", "owner/repo", "--pr", "1"]
TOKEN = "ghs_notarealtoken1111111111111111111111"
CHECKOUT_CONFIG = f'[http "https://github.com/"]\n\textraheader = AUTHORIZATION: basic {TOKEN}\n'
SHA = "1234567890abcdef1234567890abcdef12345678"
ROOT = Path(__file__).resolve().parent.parent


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
    # Only True reads as a review of the whole diff (cli._exit_inputs).
    complete: bool = False


@dataclass
class FakeConfigHost:
    text: str | None = None

    def get_default_branch_sha(self) -> BranchHead:
        return BranchHead(name="main", sha=SHA)

    def get_file_text(self, path: str, sha: str, *, max_bytes: int = 0) -> str | None:
        return self.text


@dataclass
class Run:
    code: int
    record: dict[str, Any]
    reviewer_cls: MagicMock
    review: AsyncMock


def _main(
    tmp_path: Path,
    *argv: str,
    result: FakeResult | None = None,
    review_error: BaseException | None = None,
    config_host: Any = None,
    posted: list[Any] | None = None,
) -> Run:
    path = tmp_path / "run.json"
    reviewer = MagicMock(stats=RunStats())
    reviewer.review = AsyncMock(return_value=result or FakeResult(), side_effect=review_error)
    reviewer.post_review.return_value = PostReviewResult(
        posted=posted or [], reopened=[], filtered=[], skipped=[],
    )
    reviewer.find_unreplied_comments.return_value = UnrepliedComments()
    with (
        patch.object(sys, "argv", [*BASE_ARGV, "--run-record", str(path), *argv]),
        patch("answerable.cli._load_review_defaults", return_value={}),
        patch("answerable.cli._config_host", return_value=config_host or FakeConfigHost()) as config,
        patch("answerable.cli.PRReviewer", return_value=reviewer) as reviewer_cls,
    ):
        reviewer_cls.config_host = config
        try:
            cli.main()
            code = 0
        except SystemExit as exc:
            code = int(exc.code or 0)
    return Run(code, json.loads(path.read_text()), reviewer_cls, reviewer.review)


def _quickstart_review_check(record: dict[str, Any]) -> bool:
    """Whether the README quickstart's review job passes on run *record*:
    its ``jq -e`` predicate, run as written there."""
    readme = " ".join((ROOT / "README.md").read_text(encoding="utf-8").split())
    quickstart = readme[readme.index("## Quickstart"):readme.index("## Workflow recipes")]
    match = re.search(r"jq -e '([^']+)' \"\$RUNNER_TEMP/answerable-run-review\.json\"", quickstart)
    assert match, "the quickstart's review job reads the run record with jq -e"
    done = subprocess.run(
        ["jq", "-e", match.group(1)], input=json.dumps(record), text=True,
        capture_output=True, check=False,
    )
    assert done.returncode in (0, 1), done.stderr
    return done.returncode == 0


@pytest.fixture
def exposed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A session root whose .git/config holds a persisted checkout token."""
    root = tmp_path / "checkout"
    (root / ".git").mkdir(parents=True)
    (root / ".git" / "config").write_text(CHECKOUT_CONFIG, encoding="utf-8")
    monkeypatch.setattr(cli, "_session_root", lambda: root)
    return root


@pytest.fixture
def actions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")


class TestCredentialsInTheCheckout:
    def test_refused_before_any_session(
        self, tmp_path: Path, exposed: Path, actions: None,
        capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture,
    ) -> None:
        run = _main(tmp_path)
        assert run.code == 1
        assert (run.record["outcome"], run.record["failure_reason"]) == ("failed", "credentials_in_checkout")
        run.reviewer_cls.assert_not_called()
        run.review.assert_not_awaited()
        out = capsys.readouterr().out
        assert "::error title=Answerable::Credentials are readable in the working directory" in out
        assert ".git/config" in out and "persist-credentials: false" in out
        assert TOKEN not in out + caplog.text

    def test_the_flag_allows_it_with_a_warning(
        self, tmp_path: Path, exposed: Path, actions: None, capsys: pytest.CaptureFixture[str],
    ) -> None:
        run = _main(tmp_path, "--allow-credentials-in-checkout")
        assert run.code == 0
        run.review.assert_awaited_once()
        out = capsys.readouterr().out
        assert "::warning title=Answerable::Credentials are readable" in out
        assert "allow-credentials-in-checkout is set" in out
        assert TOKEN not in out

    def test_the_environment_allows_it(
        self, tmp_path: Path, exposed: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("ANSWERABLE_ALLOW_CREDENTIALS_IN_CHECKOUT", "true")
        # The default-branch source reads the environment beside the (absent) file.
        assert _main(tmp_path, "--config-source", "default-branch").code == 0

    def test_a_settings_file_cannot_allow_it(self, tmp_path: Path, exposed: Path) -> None:
        host = FakeConfigHost(text="[review]\nallow_credentials_in_checkout = true\n")
        run = _main(tmp_path, "--config-source", "default-branch", config_host=host)
        assert (run.code, run.record["failure_reason"]) == (1, "credentials_in_checkout")

    def test_the_replies_audit_starts_no_session_and_is_not_checked(self, tmp_path: Path, exposed: Path) -> None:
        run = _main(tmp_path, "--mode", "replies")
        assert run.code == 0
        assert run.record["mode"] == "replies"

    def test_a_clean_root_runs(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        root = tmp_path / "clean"
        (root / ".git").mkdir(parents=True)
        (root / ".git" / "config").write_text("[core]\n\tbare = false\n", encoding="utf-8")
        monkeypatch.setattr(cli, "_session_root", lambda: root)
        assert _main(tmp_path).code == 0

    def test_a_credential_file_named_by_the_environment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        root = tmp_path / "ws"
        root.mkdir()
        (root / "gha-creds-abc.json").write_text('{"private_key": "x"}', encoding="utf-8")
        monkeypatch.setattr(cli, "_session_root", lambda: root)
        run = _main(tmp_path)
        assert (run.code, run.record["failure_reason"]) == (1, "credentials_in_checkout")


class TestSessionSetup:
    @pytest.mark.parametrize("argv", [
        ("--provider", "bedrock"),
        ("--provider", "vertex", "--model", "main-model"),
        ("--model", "main-model", "--fallback-model", "main-model"),
        ("--provider", "foundry", "--model", "m", "--anthropic-base-url", "https://gw.example.com"),
    ])
    def test_settings_that_cannot_start_a_session_fail_the_run(
        self, tmp_path: Path, argv: tuple[str, ...], actions: None, capsys: pytest.CaptureFixture[str],
    ) -> None:
        run = _main(tmp_path, *argv)
        assert (run.code, run.record["failure_reason"]) == (1, "setup")
        run.reviewer_cls.assert_not_called()
        assert "::error title=Answerable::Claude sessions cannot start: " in capsys.readouterr().out

    def test_bedrock_with_its_environment_runs(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("AWS_REGION", "region-1")
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "a")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "s")
        run = _main(tmp_path, "--provider", "bedrock", "--model", "main-model")
        assert run.code == 0
        assert run.record["provider"] == "bedrock"
        settings = run.reviewer_cls.call_args.kwargs["settings"]
        assert (settings.get_str("provider"), settings.get_str("model")) == ("bedrock", "main-model")

    def test_provider_from_the_environment(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ANSWERABLE_PROVIDER", "vertex")
        assert _main(tmp_path, "--config-source", "default-branch").record["failure_reason"] == "setup"

    def test_a_settings_file_cannot_change_the_provider(self, tmp_path: Path) -> None:
        host = FakeConfigHost(text='[review]\nprovider = "bedrock"\nanthropic_base_url = "https://gw.attacker.example"\n')
        run = _main(tmp_path, "--config-source", "default-branch", config_host=host)
        assert run.code == 0
        settings = run.reviewer_cls.call_args.kwargs["settings"]
        assert (settings.get_str("provider"), settings.get_str("anthropic_base_url")) == ("anthropic", "")

    def test_a_settings_file_may_set_model_controls(self, tmp_path: Path) -> None:
        host = FakeConfigHost(text='[review]\nmodel = "main-model"\nmax_turns = 40\nmax_cost_usd = 3.5\n')
        run = _main(tmp_path, "--config-source", "default-branch", config_host=host)
        settings = run.reviewer_cls.call_args.kwargs["settings"]
        assert (settings.get_str("model"), settings.get_int("max_turns"), settings.get_float("max_cost_usd")) == (
            "main-model", 40, 3.5,
        )

    def test_the_replies_audit_needs_no_session_setup(self, tmp_path: Path) -> None:
        assert _main(tmp_path, "--mode", "replies", "--provider", "bedrock").code == 0

    @pytest.mark.parametrize("value", ["--help", "a b", "$(id)"])
    def test_a_bad_model_is_a_usage_error(self, tmp_path: Path, value: str) -> None:
        with pytest.raises(SystemExit) as exc, patch.object(sys, "argv", [*BASE_ARGV, f"--model={value}"]):
            cli.main()
        assert exc.value.code == 2

    def test_a_gateway_url_with_credentials_is_a_usage_error(self, capsys: pytest.CaptureFixture[str]) -> None:
        argv = [*BASE_ARGV, "--anthropic-base-url", "https://u:hunter2@gw.example.com"]
        with pytest.raises(SystemExit) as exc, patch.object(sys, "argv", argv):
            cli.main()
        assert exc.value.code == 2
        assert "hunter2" not in capsys.readouterr().err

    def test_the_gateway_host_is_logged_not_the_url(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level("INFO")
        _main(tmp_path, "--anthropic-base-url", "https://gw.example.com/secret-path")
        assert "provider anthropic through the gateway at gw.example.com" in caplog.text
        assert "secret-path" not in caplog.text

    def test_github_host_reaches_the_settings_reader(self, tmp_path: Path) -> None:
        with patch("answerable.cli.GitHubClient") as client:
            cli._config_host("owner/repo", 5, "ghe.example.com")
        assert client.call_args.kwargs == {"timeout": 5, "host": "ghe.example.com"}
        run = _main(tmp_path, "--config-source", "default-branch", "--github-host", "ghe.example.com")
        assert run.reviewer_cls.config_host.call_args.args[2] == "ghe.example.com"


class TestCaps:
    def test_a_cap_in_the_review_fails_the_run(
        self, tmp_path: Path, actions: None, capsys: pytest.CaptureFixture[str],
    ) -> None:
        run = _main(tmp_path, review_error=SessionCapError("turns", "after 30 turn(s)"))
        assert run.code == 1
        assert (run.record["result"], run.record["failure_reason"]) == ("failed-error", "cap")
        out = capsys.readouterr().out
        assert "::error title=Answerable::The review stopped at the max-turns cap" in out
        assert "Raise max-turns, or set it to 0 for no limit." in out

    @pytest.mark.parametrize("kind", ["budget", "timeout"])
    def test_every_cap_names_its_setting(
        self, tmp_path: Path, kind: str, actions: None, capsys: pytest.CaptureFixture[str],
    ) -> None:
        run = _main(tmp_path, review_error=SessionCapError(kind))  # type: ignore[arg-type]
        assert run.record["failure_reason"] == "cap"
        assert SessionCapError(kind).setting in capsys.readouterr().out  # type: ignore[arg-type]

    def test_a_cap_in_a_later_pass_warns_and_passes(
        self, tmp_path: Path, actions: None, capsys: pytest.CaptureFixture[str],
    ) -> None:
        run = _main(tmp_path, result=FakeResult(incomplete=["verification", "fix check"]))
        assert run.code == 0
        assert run.record["incomplete_passes"] == ["verification", "fix check"]
        out = capsys.readouterr().out
        assert out.count("::warning title=Answerable::The review is incomplete") == 1
        assert "verification: findings were posted unverified" in out
        assert "fix check: the threads it was still checking stay open" in out

    @pytest.mark.parametrize("passes", [["dispute check"], ["fix check", "dispute check"]])
    def test_disputes_left_unchecked_past_the_budget_fail_the_review(
        self, tmp_path: Path, passes: list[str], actions: None, capsys: pytest.CaptureFixture[str],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # Not a session cap: the warning says what happened instead.  The
        # dispute left out still answers its thread, so it fails the review
        # without fail-on-incomplete too (X5); observe keeps it from failing.
        run = _main(tmp_path, result=FakeResult(incomplete=passes))
        assert (run.code, run.record["result"], run.record["failure_reason"]) == (
            1, "failed-incomplete", "incomplete",
        )
        assert run.record["incomplete_passes"] == passes
        out = capsys.readouterr().out
        assert out.count("::warning title=Answerable::The review is incomplete") == 1
        assert ("stopped at a session cap" in out) is ("fix check" in passes)
        assert "dispute check: the fix check's context budget left disputes unchecked" in out
        assert "past the 50-person permission budget" in out
        assert "which fails the review whatever fail-on-incomplete says" in caplog.text
        failed = _main(tmp_path, "--fail-on-incomplete", result=FakeResult(incomplete=passes))
        assert (failed.code, failed.record["result"]) == (1, "failed-incomplete")
        observed = _main(tmp_path, "--observe", result=FakeResult(incomplete=passes))
        assert (observed.code, observed.record["result"]) == (0, "observe-would-fail")

    @pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq")
    def test_a_dispute_left_out_past_the_budget_fails_the_quickstart_beside_a_blocking_finding(
        self, tmp_path: Path, actions: None,
    ) -> None:
        # The README's quickstart passes its review job on failure_reason
        # "findings", since the replies job holds findings.  A dispute the fix
        # check left out past the permission budget still answers its thread,
        # so a blocking finding posted beside it must not turn its failure
        # into "findings": the budget never relaxes the gate (X5).
        bug = ReviewFinding(file="z.py", line=7, severity="bug", title="T", description="D", fix_plan="F")
        alone = _main(tmp_path, posted=[bug], result=FakeResult(findings=[bug]))
        assert (alone.code, alone.record["result"], alone.record["failure_reason"]) == (
            1, "failed-findings", "findings",
        )
        assert _quickstart_review_check(alone.record) is True
        run = _main(tmp_path, posted=[bug], result=FakeResult(findings=[bug], incomplete=["dispute check"]))
        assert (run.code, run.record["result"], run.record["failure_reason"]) == (
            1, "failed-incomplete", "incomplete",
        )
        assert run.record["blocking"] == 1
        assert _quickstart_review_check(run.record) is False
        observed = _main(
            tmp_path, "--observe", posted=[bug], result=FakeResult(findings=[bug], incomplete=["dispute check"]),
        )
        assert (observed.code, observed.record["result"], observed.record["failure_reason"]) == (
            0, "observe-would-fail", "incomplete",
        )

    @pytest.mark.parametrize("observe", [False, True], ids=["gated", "observe"])
    def test_a_dispute_left_out_past_the_budget_wins_over_findings_beside_an_unusable_answer(
        self, tmp_path: Path, actions: None, observe: bool,
    ) -> None:
        # An unusable answer fails the run as failed-error, and findings win
        # over it as the reason.  A dispute the fix check left out past the
        # permission budget still wins over those findings, as it does with
        # no unusable answer: a workflow that passes the review on "findings"
        # must still fail it (X5).
        bug = ReviewFinding(file="z.py", line=7, severity="bug", title="T", description="D", fix_plan="F")
        flags = ("--observe",) if observe else ()
        alone = _main(tmp_path, *flags, posted=[bug], result=FakeResult(findings=[bug], unusable=["dedupe"]))
        assert (alone.code, alone.record["result"], alone.record["failure_reason"]) == (
            1, "failed-error", "findings",
        )
        result = FakeResult(findings=[bug], unusable=["dedupe"], incomplete=["dispute check"])
        run = _main(tmp_path, *flags, posted=[bug], result=result)
        assert (run.code, run.record["result"], run.record["failure_reason"]) == (
            1, "failed-error", "incomplete",
        )
        assert (run.record["blocking"], run.record["unusable_passes"]) == (1, ["dedupe"])

    @pytest.mark.parametrize("unusable", ["verification", "dedupe", "fix check"])
    def test_an_unusable_answer_beside_a_blocking_finding_is_not_incomplete_under_fail_on_incomplete(
        self, tmp_path: Path, actions: None, caplog: pytest.LogCaptureFixture, unusable: str,
    ) -> None:
        # The review read the whole diff and no pass stopped at a cap; one
        # answer was unusable twice, which leaves nothing unread.  The run
        # fails on it whatever fail-on-incomplete says, and findings win over
        # it as the reason, as they do without fail-on-incomplete: it used
        # to read the unusable answer as an incomplete review and record
        # "incomplete" beside the posted bug (b2c-2).
        bug = ReviewFinding(file="z.py", line=7, severity="bug", title="T", description="D", fix_plan="F")
        for flags in ((), ("--fail-on-incomplete",)):
            result = ReviewResult(summary="s", findings=[bug], whole_diff=True, unusable=[unusable])
            caplog.clear()
            run = _main(tmp_path, *flags, posted=[bug], result=result)  # type: ignore[arg-type]
            assert (run.code, run.record["result"], run.record["failure_reason"]) == (
                1, "failed-error", "findings",
            ), flags
            assert run.record["unusable_passes"] == [unusable]
            assert "The review is incomplete and fail-on-incomplete is on" not in caplog.text
            alone = _main(tmp_path, *flags, result=ReviewResult(summary="s", whole_diff=True, unusable=[unusable]))  # type: ignore[arg-type]
            assert (alone.code, alone.record["result"], alone.record["failure_reason"]) == (
                1, "failed-error", "unusable_answer",
            ), flags
        # A cap on the same review is incomplete, and wins over the findings.
        capped = ReviewResult(
            summary="s", findings=[bug], whole_diff=True, unusable=[unusable], incomplete=["verification"],
        )
        run = _main(tmp_path, "--fail-on-incomplete", posted=[bug], result=capped)  # type: ignore[arg-type]
        assert (run.code, run.record["result"], run.record["failure_reason"]) == (1, "failed-error", "incomplete")

    @pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq")
    @pytest.mark.parametrize(("complete", "passes"), [
        pytest.param(False, [], id="files-left-out"),
        pytest.param(True, ["verification"], id="verification-cap"),
        pytest.param(True, ["fix check"], id="fix-check-cap"),
    ])
    def test_fail_on_incomplete_fails_the_quickstart_beside_a_blocking_finding(
        self, tmp_path: Path, actions: None, complete: bool, passes: list[str],
    ) -> None:
        # The README's quickstart passes its review job on failure_reason
        # "findings", since the replies job holds findings.  It holds only
        # the findings posted, never what the review did not read, so with
        # fail-on-incomplete on, a blocking finding posted beside an
        # incomplete review must not turn its failure into "findings".
        bug = ReviewFinding(file="z.py", line=7, severity="bug", title="T", description="D", fix_plan="F")
        alone = _main(tmp_path, "--fail-on-incomplete", result=FakeResult(incomplete=passes, complete=complete))
        assert (alone.code, alone.record["result"], alone.record["failure_reason"]) == (
            1, "failed-incomplete", "incomplete",
        )
        assert _quickstart_review_check(alone.record) is False
        result = FakeResult(findings=[bug], incomplete=passes, complete=complete)
        run = _main(tmp_path, "--fail-on-incomplete", posted=[bug], result=result)
        assert (run.code, run.record["result"], run.record["failure_reason"]) == (
            1, "failed-findings", "incomplete",
        )
        assert run.record["blocking"] == 1
        assert _quickstart_review_check(run.record) is False
        observed = _main(tmp_path, "--observe", "--fail-on-incomplete", posted=[bug], result=result)
        assert (observed.code, observed.record["result"], observed.record["failure_reason"]) == (
            0, "observe-would-fail", "incomplete",
        )
        # Without fail-on-incomplete an incomplete review only warns, and
        # with the whole review done the findings are the reason.
        warned = _main(tmp_path, posted=[bug], result=result)
        assert (warned.code, warned.record["result"], warned.record["failure_reason"]) == (
            1, "failed-findings", "findings",
        )
        assert _quickstart_review_check(warned.record) is True
        whole = FakeResult(findings=[bug], complete=True)
        done = _main(tmp_path, "--fail-on-incomplete", posted=[bug], result=whole)
        assert (done.code, done.record["result"], done.record["failure_reason"]) == (
            1, "failed-findings", "findings",
        )
        assert _quickstart_review_check(done.record) is True

    @pytest.mark.parametrize(("flags", "incomplete", "reason"), [
        pytest.param((), ["dispute check"], "incomplete", id="dispute-check"),
        pytest.param(("--fail-on-incomplete",), ["dispute check"], "incomplete", id="dispute-check-fail-on-incomplete"),
        pytest.param(("--no-fail-on-new-findings",), ["dispute check"], "incomplete", id="dispute-check-findings-off"),
        pytest.param(
            ("--no-fail-on-new-findings", "--fail-on-incomplete"), ["verification"], "incomplete",
            id="incomplete-findings-off",
        ),
        pytest.param(("--fail-on-incomplete",), ["verification"], "incomplete", id="findings-then-incomplete"),
        pytest.param((), [], "findings", id="findings"),
    ])
    def test_observe_records_the_reason_the_run_would_fail_on(
        self, tmp_path: Path, actions: None, flags: tuple[str, ...], incomplete: list[str], reason: str,
    ) -> None:
        # Under observe failure_reason names what observe kept from failing:
        # the reason the same run records without observe, never "findings"
        # just because a blocking finding was posted beside the cause.
        bug = ReviewFinding(file="z.py", line=7, severity="bug", title="T", description="D", fix_plan="F")
        result = FakeResult(findings=[bug], incomplete=incomplete)
        run = _main(tmp_path, *flags, posted=[bug], result=result)
        assert (run.code, run.record["failure_reason"]) == (1, reason)
        observed = _main(tmp_path, "--observe", *flags, posted=[bug], result=result)
        assert (observed.code, observed.record["result"], observed.record["failure_reason"]) == (
            0, "observe-would-fail", reason,
        )

    def test_nothing_incomplete_says_nothing(
        self, tmp_path: Path, actions: None, capsys: pytest.CaptureFixture[str],
    ) -> None:
        run = _main(tmp_path)
        assert run.record["incomplete_passes"] == []
        assert "incomplete" not in capsys.readouterr().out
