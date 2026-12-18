"""tamper-check, the marker key as a secret, and the exit rule for tampering."""

from __future__ import annotations

import json
import logging
import os
import sys
from collections import Counter
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from answerable import cli
from answerable.gate import ExitInputs, Result, decide_exit
from answerable.review import PostReviewResult, UnrepliedComments
from answerable.sdk import RunStats
from answerable.settings import Settings, values_from_file
from answerable.trust import Tampering

BASE_ARGV = ["answerable", "--repo", "owner/repo", "--pr", "1"]
EDITED = [Tampering("edited", "review 1", "edited by mallory")]


def _main(path: Path, *argv: str, tampering: object = None, env: bool = False, **reviewer: Any) -> int:
    mock = MagicMock(stats=RunStats(sessions=0, tool_counts=Counter(), cost_usd=None), **reviewer)
    mock.find_unreplied_comments.return_value = UnrepliedComments(tampering=tampering)  # type: ignore[arg-type]
    mock.check_tampering.return_value = tampering
    mock.post_review.return_value = PostReviewResult(posted=[], reopened=[], filtered=[], skipped=[])
    with (
        patch.object(sys, "argv", [*BASE_ARGV, "--run-record", str(path), *argv]),
        patch("answerable.cli._load_toml_defaults" if env else "answerable.cli._load_review_defaults",
              return_value={}),
        patch("answerable.cli.PRReviewer", return_value=mock),
    ):
        try:
            cli.main()
        except SystemExit as exc:
            return int(exc.code or 0)
    return 0


class TestRepliesMode:
    def test_warn_reports_but_passes(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        path = tmp_path / "run.json"
        with caplog.at_level(logging.WARNING):
            assert _main(path, "--mode", "replies", tampering=EDITED) == 0
        assert "Changed by someone else: review 1" in caplog.text
        assert json.loads(path.read_text())["result"] == "passed"

    def test_fail_fails_with_tampered(self, tmp_path: Path) -> None:
        path = tmp_path / "run.json"
        assert _main(path, "--mode", "replies", "--tamper-check", "fail", tampering=EDITED) == 1
        record = json.loads(path.read_text())
        assert (record["result"], record["failure_reason"]) == ("failed-error", "tampered")
        assert "mallory" not in path.read_text()

    def test_fail_fails_when_it_could_not_be_checked(self, tmp_path: Path) -> None:
        path = tmp_path / "run.json"
        assert _main(path, "--mode", "replies", "--tamper-check", "fail", tampering=None) == 1
        assert json.loads(path.read_text())["failure_reason"] == "tampered"

    def test_fail_passes_when_nothing_was_changed(self, tmp_path: Path) -> None:
        path = tmp_path / "run.json"
        assert _main(path, "--mode", "replies", "--tamper-check", "fail", tampering=[]) == 0

    def test_env_sets_it(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ANSWERABLE_TAMPER_CHECK", "fail")
        assert _main(tmp_path / "run.json", "--mode", "replies", tampering=EDITED, env=True) == 1

    def test_annotation_in_actions(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        _main(tmp_path / "run.json", "--mode", "replies", tampering=EDITED)
        out = capsys.readouterr().out
        assert out.count("::warning title=Answerable::Someone other than Answerable changed 1") == 1


def test_review_mode_reports_and_passes(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    result = MagicMock(findings=[], summary="s", diff="", refuted=[], revised=[], duplicates=[],
                       persisting=[], fixed=[], unusable=[], incomplete=[], complete=False)
    path = tmp_path / "run.json"
    with caplog.at_level(logging.WARNING):
        code = _main(path, "--tamper-check", "fail", tampering=EDITED, review=AsyncMock(return_value=result))
    assert code == 0
    assert "Changed by someone else" in caplog.text


def test_review_mode_survives_a_failed_check(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    result = MagicMock(findings=[], summary="s", diff="", refuted=[], revised=[], duplicates=[],
                       persisting=[], fixed=[], unusable=[], incomplete=[], complete=False)
    with caplog.at_level(logging.WARNING):
        code = _main(
            tmp_path / "run.json", tampering=EDITED, review=AsyncMock(return_value=result),
            **{"check_tampering.side_effect": RuntimeError("down")},
        )
    assert code == 0
    assert "Could not check Answerable's own reviews" in caplog.text


class TestExitRule:
    def test_tampered_fails_replies_mode_as_an_error(self) -> None:
        assert decide_exit(ExitInputs(mode="replies", tampered=True)) == (1, Result.FAILED_ERROR)
        assert decide_exit(ExitInputs(mode="replies", tampered=True, blocking_unanswered=2)) == (
            1, Result.FAILED_ERROR,
        )

    def test_tampered_does_not_change_review_mode(self) -> None:
        assert decide_exit(ExitInputs(mode="review", tampered=True)) == (0, Result.PASSED)


class TestMarkerKeySecret:
    def test_forget_secrets_drops_both_variables(self) -> None:
        env = {"ANSWERABLE_MARKER_KEY": "k" * 20, "INPUT_MARKER_KEY": "k" * 20, "ANSWERABLE_MAX_FILES": "3"}
        cli._forget_secrets(env)
        assert env == {"ANSWERABLE_MAX_FILES": "3"}

    def test_the_run_forgets_the_key_after_reading_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ANSWERABLE_MARKER_KEY", "k" * 20)
        seen: dict[str, Any] = {}

        def make(*args: Any, **kwargs: Any) -> MagicMock:
            seen["settings"] = kwargs.get("settings")
            seen["env"] = os.environ.get("ANSWERABLE_MARKER_KEY")
            mock = MagicMock(stats=RunStats(sessions=0, tool_counts=Counter(), cost_usd=None))
            mock.find_unreplied_comments.return_value = UnrepliedComments(tampering=[])
            return mock

        with (
            patch.object(sys, "argv", [*BASE_ARGV, "--mode", "replies"]),
            patch("answerable.cli._load_toml_defaults", return_value={}),
            patch("answerable.cli.PRReviewer", side_effect=make),
            pytest.raises(SystemExit),
        ):
            cli.main()
        assert seen["env"] is None
        settings = seen["settings"]
        assert isinstance(settings, Settings)
        assert settings.get_str("marker_key") == "k" * 20

    def test_settings_repr_masks_it(self) -> None:
        settings = Settings().replace(marker_key="topsecretvalue123")
        assert "topsecretvalue123" not in repr(settings)

    @pytest.mark.parametrize("value", ["shortkey", "x" * 15, "k" * 15 + "\x07"])
    def test_a_short_key_is_refused_without_quoting_it(
        self, value: str, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    ) -> None:
        assert _main(tmp_path / "run.json", "--mode", "replies", "--marker-key", value, tampering=[]) == 2
        err = capsys.readouterr().err
        assert "--marker-key" in err
        assert value not in err

    def test_it_is_never_read_from_a_settings_file(self) -> None:
        ignored: list[str] = []
        values = values_from_file({"marker_key": "f" * 20, "tamper_check": "fail"}, ignored=ignored)
        assert values == {"tamper_check": "fail"}
        assert ignored == ["marker_key (only read from flags and the environment)"]
        assert "f" * 20 not in " ".join(ignored)
