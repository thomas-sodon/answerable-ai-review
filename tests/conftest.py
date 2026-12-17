"""Shared fixtures for the answerable test suite."""

from __future__ import annotations

import pytest

from answerable.cli import _CONFIG_KEYS, _ENV_PREFIX, CONFIG_ENV_VAR, IGNORE_REPO_CONFIG_ENV_VAR
from answerable.settings import ENV_NAMES

# Variables that would change what a run reads or where it writes: CI runs
# these tests inside GitHub Actions, where most of them are set.
_RUNNER_ENV = (
    "GITHUB_ACTIONS",
    "GITHUB_STEP_SUMMARY",
    "GITHUB_OUTPUT",
    "GITHUB_EVENT_NAME",
    "GITHUB_EVENT_PATH",
    "GITHUB_REF",
    "GITHUB_RUN_ATTEMPT",
    "GITHUB_WORKFLOW_REF",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
    "ANTHROPIC_BASE_URL",
    "GH_HOST",
)


@pytest.fixture(autouse=True)
def _isolate_review_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep a developer's ANSWERABLE_* environment, and the runner's, out of every test."""
    monkeypatch.delenv(CONFIG_ENV_VAR, raising=False)
    monkeypatch.delenv(IGNORE_REPO_CONFIG_ENV_VAR, raising=False)
    for key in _CONFIG_KEYS:
        monkeypatch.delenv(_ENV_PREFIX + key.upper(), raising=False)
    for name in (*ENV_NAMES, *_RUNNER_ENV):
        monkeypatch.delenv(name, raising=False)
