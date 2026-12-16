"""Shared fixtures for the answerable test suite."""

from __future__ import annotations

import pytest

from answerable.cli import _CONFIG_KEYS, _ENV_PREFIX, CONFIG_ENV_VAR, IGNORE_REPO_CONFIG_ENV_VAR


@pytest.fixture(autouse=True)
def _isolate_review_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep a developer's ANSWERABLE_* and a CI job's GITHUB_* setup out of every test."""
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.delenv(CONFIG_ENV_VAR, raising=False)
    monkeypatch.delenv(IGNORE_REPO_CONFIG_ENV_VAR, raising=False)
    for key in _CONFIG_KEYS:
        monkeypatch.delenv(_ENV_PREFIX + key.upper(), raising=False)
