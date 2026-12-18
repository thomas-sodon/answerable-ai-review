"""Provider setup for Claude sessions and the GitHub host for gh."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from answerable.github import GitHubClient
from answerable.provider import (
    base_url_host,
    gh_env,
    github_host,
    is_enterprise_server,
    provider_problems,
    session_env,
)
from answerable.settings import Settings


def _settings(**values: Any) -> Settings:
    return Settings(values)


class TestSessionEnv:
    def test_anthropic_changes_nothing(self) -> None:
        assert session_env(_settings()) == {}

    @pytest.mark.parametrize(("provider", "switch"), [
        ("bedrock", "CLAUDE_CODE_USE_BEDROCK"),
        ("vertex", "CLAUDE_CODE_USE_VERTEX"),
        ("foundry", "CLAUDE_CODE_USE_FOUNDRY"),
    ])
    def test_one_switch_on_and_the_others_cleared(self, provider: str, switch: str) -> None:
        env = session_env(_settings(provider=provider, model="m"))
        assert env[switch] == "1"
        assert sorted(v for k, v in env.items() if k != switch) == ["", ""]

    def test_gateway(self) -> None:
        assert session_env(_settings(anthropic_base_url="https://gw.example.com/v1")) == {
            "ANTHROPIC_BASE_URL": "https://gw.example.com/v1",
        }

    def test_base_url_host(self) -> None:
        assert base_url_host(_settings(anthropic_base_url="https://gw.example.com:8443/v1")) == "gw.example.com"
        assert base_url_host(_settings()) is None


class TestProviderProblems:
    def test_anthropic_needs_nothing_here(self) -> None:
        # The API key is checked by the action and by Claude Code itself.
        assert provider_problems(_settings(), {}) == []

    def test_gateway_only_with_anthropic(self) -> None:
        problems = provider_problems(
            _settings(provider="foundry", model="m", anthropic_base_url="https://gw.example.com"),
            {"ANTHROPIC_FOUNDRY_RESOURCE": "r"},
        )
        assert problems == ["anthropic-base-url works only with provider anthropic, not foundry"]

    @pytest.mark.parametrize("env", [
        {"AWS_REGION": "r", "AWS_BEARER_TOKEN_BEDROCK": "t"},
        {"AWS_REGION": "r", "AWS_ACCESS_KEY_ID": "a", "AWS_SECRET_ACCESS_KEY": "s"},
        {"AWS_REGION": "r", "AWS_PROFILE": "p"},
        {"AWS_REGION": "r", "AWS_WEB_IDENTITY_TOKEN_FILE": "/f", "AWS_ROLE_ARN": "arn"},
        {"AWS_REGION": "r", "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI": "/x"},
        {"AWS_REGION": "r", "CLAUDE_CODE_SKIP_BEDROCK_AUTH": "1"},
    ])
    def test_bedrock_credentials(self, env: dict[str, str]) -> None:
        assert provider_problems(_settings(provider="bedrock", model="m"), env) == []

    @pytest.mark.parametrize("env", [
        {"AWS_REGION": "r"},
        {"AWS_REGION": "r", "AWS_ACCESS_KEY_ID": "a"},  # half a key pair
        {"AWS_REGION": "r", "AWS_BEARER_TOKEN_BEDROCK": "  "},
        {"AWS_REGION": "r", "CLAUDE_CODE_SKIP_BEDROCK_AUTH": "0"},
    ])
    def test_bedrock_without_credentials(self, env: dict[str, str]) -> None:
        problems = provider_problems(_settings(provider="bedrock", model="m"), env)
        assert len(problems) == 1 and problems[0].startswith("provider bedrock needs AWS credentials")

    def test_bedrock_needs_a_region(self) -> None:
        problems = provider_problems(_settings(provider="bedrock", model="m"), {"AWS_PROFILE": "p"})
        assert problems == ["provider bedrock needs AWS_REGION in the environment"]

    def test_vertex(self) -> None:
        settings = _settings(provider="vertex", model="m")
        assert provider_problems(settings, {"CLOUD_ML_REGION": "r", "ANTHROPIC_VERTEX_PROJECT_ID": "p"}) == []
        assert provider_problems(settings, {"CLOUD_ML_REGION": "r"}) == [
            "provider vertex needs ANTHROPIC_VERTEX_PROJECT_ID in the environment",
        ]

    @pytest.mark.parametrize("name", ["ANTHROPIC_FOUNDRY_RESOURCE", "ANTHROPIC_FOUNDRY_BASE_URL"])
    def test_foundry(self, name: str) -> None:
        settings = _settings(provider="foundry", model="m")
        assert provider_problems(settings, {name: "x"}) == []
        assert len(provider_problems(settings, {})) == 1

    @pytest.mark.parametrize("provider", ["bedrock", "vertex", "foundry"])
    def test_every_other_provider_needs_a_model(self, provider: str) -> None:
        problems = provider_problems(_settings(provider=provider), {})
        assert problems[0].startswith(f"provider {provider} needs the model setting")

    def test_problems_never_quote_values(self) -> None:
        secret = "AKIA-not-a-real-key"
        problems = provider_problems(_settings(provider="bedrock", model="m"), {"AWS_ACCESS_KEY_ID": secret})
        assert problems and all(secret not in p for p in problems)

    def test_reads_the_process_environment_by_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ANTHROPIC_FOUNDRY_RESOURCE", "r")
        assert provider_problems(_settings(provider="foundry", model="m")) == []


class TestGitHubHost:
    def test_setting_wins(self) -> None:
        assert github_host(_settings(github_host="GHE.example.com"), {"GH_HOST": "other.example"}) == "ghe.example.com"

    def test_then_gh_host(self) -> None:
        assert github_host(_settings(), {"GH_HOST": " ghe.example.com "}) == "ghe.example.com"

    def test_then_github_com(self) -> None:
        assert github_host(_settings(), {}) == "github.com"

    @pytest.mark.parametrize(("host", "enterprise"), [
        ("github.com", False), ("GitHub.com", False), ("octo.ghe.com", False),
        ("ghe.example.com", True), ("ghe.example.com:8443", True), ("github.com.evil.example", True),
    ])
    def test_enterprise_server(self, host: str, enterprise: bool) -> None:
        assert is_enterprise_server(host) is enterprise


class TestGhEnv:
    def test_no_host_inherits(self) -> None:
        assert gh_env(None) is None
        assert gh_env("") is None

    def test_github_com_sets_only_the_host(self) -> None:
        env = gh_env("github.com", {"GH_TOKEN": "t", "PATH": "/bin"})
        assert env == {"GH_TOKEN": "t", "PATH": "/bin", "GH_HOST": "github.com"}

    def test_enterprise_server_gets_the_token(self) -> None:
        env = gh_env("ghe.example.com", {"GH_TOKEN": "t"})
        assert env is not None
        assert (env["GH_HOST"], env["GH_ENTERPRISE_TOKEN"]) == ("ghe.example.com", "t")

    def test_github_token_is_the_second_choice(self) -> None:
        env = gh_env("ghe.example.com", {"GITHUB_TOKEN": "g"})
        assert env is not None and env["GH_ENTERPRISE_TOKEN"] == "g"

    @pytest.mark.parametrize("name", ["GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"])
    def test_an_enterprise_token_already_set_is_kept(self, name: str) -> None:
        env = gh_env("ghe.example.com", {"GH_TOKEN": "t", name: "e"})
        assert env is not None and env[name] == "e"
        if name == "GITHUB_ENTERPRISE_TOKEN":
            assert "GH_ENTERPRISE_TOKEN" not in env

    def test_ghe_com_is_not_given_an_enterprise_token(self) -> None:
        env = gh_env("octo.ghe.com", {"GH_TOKEN": "t"})
        assert env is not None and "GH_ENTERPRISE_TOKEN" not in env

    def test_the_callers_environment_is_not_changed(self) -> None:
        environ = {"GH_TOKEN": "t"}
        gh_env("ghe.example.com", environ)
        assert environ == {"GH_TOKEN": "t"}


class TestGitHubClientHost:
    @staticmethod
    def _env_of(client: GitHubClient) -> Any:
        completed = MagicMock(returncode=0, stdout="{}", stderr="")
        with patch("answerable.github.subprocess.run", return_value=completed) as run:
            client._run(["api", "user"])
        return run.call_args.kwargs.get("env")

    def test_without_a_host_gh_inherits_the_environment(self) -> None:
        assert self._env_of(GitHubClient("o/r")) is None

    def test_with_a_host_gh_gets_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("GH_TOKEN", "t")
        env = self._env_of(GitHubClient("o/r", host="ghe.example.com"))
        assert env["GH_HOST"] == "ghe.example.com"
        assert env["GH_ENTERPRISE_TOKEN"] == "t"
