"""Shared fixtures for the answerable test suite."""

from __future__ import annotations

from pathlib import Path

import pytest

from answerable import cli
from answerable.cli import _CONFIG_KEYS, _ENV_PREFIX, CONFIG_ENV_VAR, IGNORE_REPO_CONFIG_ENV_VAR
from answerable.credentials import CREDENTIAL_FILE_VARS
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
    # Provider credentials and credential files (provider.py, credentials.py).
    "ANTHROPIC_AUTH_TOKEN",
    "AWS_REGION",
    "AWS_BEARER_TOKEN_BEDROCK",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_PROFILE",
    "AWS_ROLE_ARN",
    "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
    "AWS_CONTAINER_CREDENTIALS_FULL_URI",
    "CLAUDE_CODE_SKIP_BEDROCK_AUTH",
    "CLOUD_ML_REGION",
    "ANTHROPIC_VERTEX_PROJECT_ID",
    "ANTHROPIC_FOUNDRY_RESOURCE",
    "ANTHROPIC_FOUNDRY_BASE_URL",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
    *CREDENTIAL_FILE_VARS,
)


@pytest.fixture(autouse=True)
def _isolate_review_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep a developer's ANSWERABLE_* environment, and a CI job's GITHUB_* and runner setup, out of every test."""
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.delenv(CONFIG_ENV_VAR, raising=False)
    monkeypatch.delenv(IGNORE_REPO_CONFIG_ENV_VAR, raising=False)
    for key in _CONFIG_KEYS:
        monkeypatch.delenv(_ENV_PREFIX + key.upper(), raising=False)
    for name in (*ENV_NAMES, *_RUNNER_ENV):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(scope="session")
def _empty_session_root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("session-root")


@pytest.fixture(autouse=True)
def _isolate_session_root(monkeypatch: pytest.MonkeyPatch, _empty_session_root: Path) -> None:
    """Scan an empty directory for credentials, not the checkout running the tests.

    In CI that checkout's .git/config holds actions/checkout's token, which
    would make every review run in a test refuse to start.  Tests of the
    refusal point ``cli._session_root`` at a directory of their own.
    """
    monkeypatch.setattr(cli, "_session_root", lambda: _empty_session_root)
