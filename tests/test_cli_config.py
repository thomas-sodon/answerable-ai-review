"""Config-file and environment-variable defaults for the CLI."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from answerable.cli import _load_review_defaults


class TestConfigFiles:
    def test_explicit_config_env_var_wins(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        explicit = tmp_path / "custom.toml"
        explicit.write_text("[review]\nmax_files = 7\n")
        cwd = tmp_path / "cwd"
        cwd.mkdir()
        (cwd / "answerable.toml").write_text("[review]\nmax_files = 99\n")
        monkeypatch.setenv("ANSWERABLE_CONFIG", str(explicit))
        with patch("answerable.cli.Path.cwd", return_value=cwd):
            result = _load_review_defaults()
        assert result["max_files"] == 7

    def test_answerable_toml_is_read(self, tmp_path: Path) -> None:
        cwd = tmp_path / "cwd"
        cwd.mkdir()
        (cwd / "answerable.toml").write_text("[review]\ngh_timeout = 11\n")
        with patch("answerable.cli.Path.cwd", return_value=cwd):
            result = _load_review_defaults()
        assert result["gh_timeout"] == 11

    def test_missing_explicit_config_falls_through(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ANSWERABLE_CONFIG", str(tmp_path / "absent.toml"))
        cwd = tmp_path / "cwd"
        cwd.mkdir()
        with patch("answerable.cli.Path.cwd", return_value=cwd):
            result = _load_review_defaults()
        assert result == {}

    def test_a_missing_explicit_config_is_named_in_a_warning(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        missing = tmp_path / "absent.toml"
        monkeypatch.setenv("ANSWERABLE_CONFIG", str(missing))
        cwd = tmp_path / "cwd"
        cwd.mkdir()
        (cwd / "answerable.toml").write_text("[review]\nmax_files = 4\n")
        with patch("answerable.cli.Path.cwd", return_value=cwd):
            result = _load_review_defaults()
        assert result == {"max_files": 4}
        (warning,) = [r for r in caplog.records if r.levelname == "WARNING"]
        assert f"ANSWERABLE_CONFIG names {missing}, which is not a file" in warning.getMessage()

    def test_checkout_file_can_be_ignored_but_not_an_explicit_one(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / "answerable.toml").write_text("[review]\nmax_files = 0\n")
        monkeypatch.setenv("ANSWERABLE_IGNORE_REPO_CONFIG", "1")
        assert _load_review_defaults() == {}
        monkeypatch.setenv("ANSWERABLE_CONFIG", "answerable.toml")
        assert _load_review_defaults()["max_files"] == 0


class TestEnvOverrides:
    def test_env_overrides_file_values(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        cwd = tmp_path / "cwd"
        cwd.mkdir()
        (cwd / "answerable.toml").write_text("[review]\nmax_diff_chars = 1000\nmax_files = 5\n")
        monkeypatch.setenv("ANSWERABLE_MAX_DIFF_CHARS", " 2000 ")
        monkeypatch.setenv("ANSWERABLE_REQUIRE_COMMENT_REPLIES", "1")
        with patch("answerable.cli.Path.cwd", return_value=cwd):
            result = _load_review_defaults()
        assert result["max_diff_chars"] == 2000
        assert result["max_files"] == 5
        assert result["require_comment_replies"] == 1

    def test_invalid_and_blank_env_values_ignored(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        cwd = tmp_path / "cwd"
        cwd.mkdir()
        monkeypatch.setenv("ANSWERABLE_MAX_FILES", "lots")
        monkeypatch.setenv("ANSWERABLE_GH_TIMEOUT", "   ")
        with patch("answerable.cli.Path.cwd", return_value=cwd):
            result = _load_review_defaults()
        assert result == {}

    def test_env_only_without_config_file(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        cwd = tmp_path / "cwd"
        cwd.mkdir()
        monkeypatch.setenv("ANSWERABLE_GH_TIMEOUT", "45")
        with patch("answerable.cli.Path.cwd", return_value=cwd):
            result = _load_review_defaults()
        assert result == {"gh_timeout": 45}


class TestMaxShardsPrecedence:
    def test_file_then_env(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        cwd = tmp_path / "cwd"
        cwd.mkdir()
        (cwd / "answerable.toml").write_text("[review]\nmax_shards = 3\n")
        with patch("answerable.cli.Path.cwd", return_value=cwd):
            assert _load_review_defaults()["max_shards"] == 3
            monkeypatch.setenv("ANSWERABLE_MAX_SHARDS", "5")
            assert _load_review_defaults()["max_shards"] == 5

    def test_invalid_env_value_ignored(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ANSWERABLE_MAX_SHARDS", "many")
        with patch("answerable.cli.Path.cwd", return_value=tmp_path):
            assert _load_review_defaults() == {}
