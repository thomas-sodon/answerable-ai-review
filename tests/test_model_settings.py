"""The model, cap, provider and host settings: table entries, validation, layers."""

from __future__ import annotations

import typing

import pytest

from answerable import sdk
from answerable.settings import (
    EFFORT_LEVELS,
    PROVIDERS,
    SPEC_BY_NAME,
    coerce,
    validate_base_url,
    validate_host,
    validate_model_id,
    values_from_env,
    values_from_file,
)

NEW_SETTINGS = {
    # name: (type, default, input)
    "model": ("str", "", "model"),
    "fallback_model": ("str", "", "fallback-model"),
    "light_model": ("str", "", "light-model"),
    "effort": ("enum", "high", "effort"),
    "max_turns": ("int", 0, "max-turns"),
    "max_cost_usd": ("float", 0.0, "max-cost-usd"),
    "session_timeout_minutes": ("int", 0, "session-timeout-minutes"),
    "provider": ("enum", "anthropic", "provider"),
    "anthropic_base_url": ("str", "", "anthropic-base-url"),
    "github_host": ("str", "", "github-host"),
    "allow_credentials_in_checkout": ("bool", False, "allow-credentials-in-checkout"),
}
NEVER_FROM_A_FILE = ("provider", "anthropic_base_url", "github_host", "allow_credentials_in_checkout")


class TestTable:
    @pytest.mark.parametrize("name", sorted(NEW_SETTINGS))
    def test_entry(self, name: str) -> None:
        spec = SPEC_BY_NAME[name]
        assert (spec.type, spec.default, spec.input) == NEW_SETTINGS[name]

    @pytest.mark.parametrize("name", NEVER_FROM_A_FILE)
    def test_never_read_from_a_file(self, name: str) -> None:
        assert SPEC_BY_NAME[name].file_ok is False

    @pytest.mark.parametrize("name", ["model", "fallback_model", "light_model", "effort", "max_turns",
                                      "max_cost_usd", "session_timeout_minutes"])
    def test_model_controls_may_come_from_a_file(self, name: str) -> None:
        assert SPEC_BY_NAME[name].file_ok is True

    def test_effort_levels_are_the_sdks(self) -> None:
        assert typing.get_args(sdk.Effort) == EFFORT_LEVELS
        assert SPEC_BY_NAME["effort"].choices == EFFORT_LEVELS

    def test_default_effort_is_todays(self) -> None:
        # Every session ran at this effort before the setting existed.
        assert SPEC_BY_NAME["effort"].default == sdk.REVIEW_EFFORT == "high"

    def test_providers(self) -> None:
        assert PROVIDERS == ("anthropic", "bedrock", "vertex", "foundry")
        assert SPEC_BY_NAME["provider"].choices == PROVIDERS


class TestFileLayer:
    def test_a_file_cannot_change_the_provider_gateway_host_or_credential_check(self) -> None:
        ignored: list[str] = []
        values = values_from_file({
            "provider": "bedrock",
            "anthropic_base_url": "https://gateway.attacker.example",
            "github_host": "attacker.example",
            "allow_credentials_in_checkout": True,
            "model": "main-model",
        }, ignored=ignored)
        assert values == {"model": "main-model"}
        assert sorted(ignored) == sorted(f"{name} (only read from flags and the environment)" for name in NEVER_FROM_A_FILE)

    def test_a_file_in_the_checkout_keeps_only_the_legacy_keys(self) -> None:
        ignored: list[str] = []
        assert values_from_file({"max_cost_usd": 100.0, "model": "x"}, restricted=True, ignored=ignored) == {}
        assert len(ignored) == 2

    def test_the_environment_can_set_them(self) -> None:
        values = values_from_env({
            "ANSWERABLE_PROVIDER": "vertex", "ANSWERABLE_GITHUB_HOST": "ghe.example.com",
            "ANSWERABLE_ALLOW_CREDENTIALS_IN_CHECKOUT": "true", "ANSWERABLE_MAX_COST_USD": "2.5",
        })
        assert values == {
            "provider": "vertex", "github_host": "ghe.example.com",
            "allow_credentials_in_checkout": True, "max_cost_usd": 2.5,
        }


class TestValidation:
    @pytest.mark.parametrize("name", ["max_turns", "session_timeout_minutes", "max_cost_usd"])
    def test_negative_caps_are_refused(self, name: str) -> None:
        with pytest.raises(ValueError, match="below 0"):
            coerce(SPEC_BY_NAME[name], "-1", origin="cli")

    @pytest.mark.parametrize("value", ["inf", "nan", "-inf"])
    def test_cost_must_be_finite(self, value: str) -> None:
        with pytest.raises(ValueError):
            coerce(SPEC_BY_NAME["max_cost_usd"], value, origin="env")

    @pytest.mark.parametrize("value", [
        "", "main-model", "provider.main-model-v1:0", "arn:aws:bedrock:region:1:inference-profile/x",
        "main-model@20990101", "main-model[1m]", "a+b",
    ])
    def test_model_ids(self, value: str) -> None:
        assert validate_model_id(value) is None

    @pytest.mark.parametrize("value", [
        "--dangerously-skip-permissions", "-m", "a b", "a\nb", "a;rm -rf /", "$(id)", "`id`",
        "x" * 257, "a\"b", "a'b", "a\\b",
    ])
    def test_not_model_ids(self, value: str) -> None:
        assert validate_model_id(value) is not None

    def test_model_settings_are_validated(self) -> None:
        for name in ("model", "fallback_model", "light_model"):
            with pytest.raises(ValueError, match="not a model ID"):
                coerce(SPEC_BY_NAME[name], "--help", origin="cli")

    @pytest.mark.parametrize("value", ["", "github.com", "ghe.example.com", "ghe.example.com:8443", "a-b.c"])
    def test_hosts(self, value: str) -> None:
        assert validate_host(value) is None

    @pytest.mark.parametrize("value", [
        "https://ghe.example.com", "ghe.example.com/path", "user@ghe.example.com", "-x.example",
        "a..b", "a b", "ghe.example.com\n", "x" * 254, "ghe.example.com:port",
    ])
    def test_not_hosts(self, value: str) -> None:
        assert validate_host(value) is not None

    @pytest.mark.parametrize("value", [
        "", "https://gateway.example.com", "https://gateway.example.com/v1/", "http://localhost:4000",
    ])
    def test_base_urls(self, value: str) -> None:
        assert validate_base_url(value) is None

    @pytest.mark.parametrize(("value", "reason"), [
        ("https://user:secret@gateway.example.com", "holds credentials"),
        ("https://token@gateway.example.com", "holds credentials"),
        ("javascript:alert(1)", "not an http or https URL"),
        ("file:///etc/passwd", "not an http or https URL"),
        ("gateway.example.com", "not an http or https URL"),
        ("https://", "not an http or https URL"),
        ("https://gateway.example.com?key=secret", "query or fragment"),
        ("https://gateway.example.com/#x", "query or fragment"),
        ("https://gateway.example.com/a b", "spaces or control"),
        ("https://gateway.example.com/\n", "spaces or control"),
        ("https://gateway.example.com:99999", "bad port"),
    ])
    def test_not_base_urls(self, value: str, reason: str) -> None:
        problem = validate_base_url(value)
        assert problem is not None and reason in problem
        assert "secret" not in problem

    def test_a_refused_url_is_not_quoted(self) -> None:
        with pytest.raises(ValueError) as exc:
            coerce(SPEC_BY_NAME["anthropic_base_url"], "https://u:hunter2@gw.example.com", origin="env")
        assert "hunter2" not in str(exc.value)
