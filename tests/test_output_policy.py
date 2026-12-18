"""The output policy: which links stay, and which suggestions are posted."""

from __future__ import annotations

import pytest

from answerable.output import OutputPolicy
from answerable.settings import Settings, values_from_env


def test_default_policy_links_to_github_only() -> None:
    policy = OutputPolicy()
    assert policy.hosts == frozenset({"github.com"})
    assert policy.clean("[x](https://github.com/a)") == "[x](https://github.com/a)"
    assert policy.clean("[x](https://docs.example.com/a)") != "[x](https://docs.example.com/a)"


def test_policy_from_settings_adds_the_github_host_and_allowed_domains() -> None:
    settings = Settings().replace(
        github_host="ghe.example.com:8443", allowed_link_domains=["Docs.Example.com"],
    )
    policy = OutputPolicy.from_settings(settings)
    assert policy.hosts == frozenset({"ghe.example.com", "docs.example.com"})
    assert policy.clean("[d](https://docs.example.com/a)") == "[d](https://docs.example.com/a)"
    assert policy.clean("[g](https://github.com/a)") != "[g](https://github.com/a)"


def test_policy_counts_the_strings_it_rewrites() -> None:
    policy = OutputPolicy()
    policy.clean("plain")
    assert policy.rewritten == 0
    policy.clean("<b>bold</b>")
    policy.clean("cc @octocat")
    assert policy.rewritten == 2
    # Cleaning again before posting is not counted.
    policy.reclean("<b>again</b>")
    assert policy.rewritten == 2


def test_policy_returns_text_only() -> None:
    policy = OutputPolicy()
    assert policy.clean(None) == ""
    assert policy.clean(3) == ""
    assert policy.reclean(None) == ""


@pytest.mark.parametrize("code", [
    "x = 1\n```\n<!-- y -->",
    "x = 1 <!-- hidden -->",
    "token = 'ghp_" + "a" * 36 + "'",
    "if is_admin\u202e:\n    pass",
    "a\u200b = 1",
    "",
    "   ",
    None,
    42,
])
def test_unsafe_suggestions_are_refused(code: object) -> None:
    assert OutputPolicy().suggestion(code, "src/a.py") is None


# Hidden characters beyond the direction and zero-width marks: the Arabic
# letter mark (a direction control), the Mongolian vowel separator, the word
# joiner and the invisible operators, a soft hyphen, a tag, a variation
# selector, an escape and a lone surrogate.  Cleaning removes each of them.
@pytest.mark.parametrize("hidden", [
    "\u061c", "\u180e", "\u2060", "\u2061", "\u2062", "\u2063", "\u2064", "\u00ad",
    "\U000e0041", "\ufe0f", "\x1b", "\ud800",
])
def test_a_suggestion_with_a_hidden_character_is_refused(hidden: str) -> None:
    assert OutputPolicy().suggestion(f"if is_admin{hidden}:\n    pass", "src/a.py") is None


def test_a_suggestion_keeps_its_tabs_and_line_breaks() -> None:
    assert OutputPolicy().suggestion("if a:\n\treturn x", "src/a.py") == "if a:\n\treturn x"


@pytest.mark.parametrize("file", [
    ".github/workflows/ci.yml", "package-lock.json", "CODEOWNERS", "answerable.toml",
])
def test_no_suggestion_on_a_sensitive_path(file: str) -> None:
    assert OutputPolicy().suggestion("x = 1", file) is None


def test_suggestions_on_other_paths_are_kept_as_written() -> None:
    assert OutputPolicy().suggestion("if a < b:\n    return x", "src/a.py") == "if a < b:\n    return x"


def test_sensitive_paths_setting_adds_paths() -> None:
    policy = OutputPolicy.from_settings(Settings().replace(sensitive_paths=["deploy/**"]))
    assert policy.suggestion("x = 1", "deploy/values.yaml") is None
    assert policy.suggestion("x = 1", "src/a.py") == "x = 1"


def test_the_instructions_and_learnings_files_are_sensitive() -> None:
    settings = Settings().replace(instructions_file="docs/rules.md", learnings_file="team/known.md")
    policy = OutputPolicy.from_settings(settings)
    assert policy.suggestion("x", "docs/rules.md") is None
    assert policy.suggestion("x", "team/known.md") is None
    assert policy.suggestion("x", "other/docs/rules.md") == "x"
    off = OutputPolicy.from_settings(Settings().replace(instructions_file="off"))
    assert off.suggestion("x", "off") == "x"


@pytest.mark.parametrize("name,raw", [
    ("ANSWERABLE_ALLOWED_LINK_DOMAINS", "docs.example.com,evil.com:8080"),
    ("ANSWERABLE_ALLOWED_LINK_DOMAINS", "https://docs.example.com"),
    ("ANSWERABLE_SENSITIVE_PATHS", "deploy/**\n/"),
    ("ANSWERABLE_SENSITIVE_PATHS", "a\\b"),
    ("ANSWERABLE_SENSITIVE_PATHS_POLICY", "sometimes"),
])
def test_invalid_output_settings_are_refused(name: str, raw: str) -> None:
    ignored: list[str] = []
    assert values_from_env({name: raw}, ignored=ignored) == {}
    assert len(ignored) == 1


def test_output_settings_defaults() -> None:
    settings = Settings()
    assert settings.get_list("allowed_link_domains") == []
    assert settings.get_list("sensitive_paths") == []
    assert settings.get_str("sensitive_paths_policy") == "flag"
    values = values_from_env({
        "ANSWERABLE_ALLOWED_LINK_DOMAINS": "docs.example.com, wiki.example.com",
        "ANSWERABLE_SENSITIVE_PATHS": "deploy/**\n*.tf",
        "ANSWERABLE_SENSITIVE_PATHS_POLICY": "off",
    })
    assert values == {
        "allowed_link_domains": ["docs.example.com", "wiki.example.com"],
        "sensitive_paths": ["deploy/**", "*.tf"],
        "sensitive_paths_policy": "off",
    }
