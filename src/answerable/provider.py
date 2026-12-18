"""Where Claude sessions are served from, and which GitHub host ``gh`` talks to.

``provider`` picks the Anthropic API (the default), Amazon Bedrock, Google
Vertex AI or Microsoft Foundry.  Claude Code reads the choice from
``CLAUDE_CODE_USE_*`` variables, which :func:`session_env` sets for every
session, and its credentials from the environment, which
:func:`provider_problems` checks before the first session so that a missing
variable is one clear error rather than a failed session.  Model IDs differ
between providers, so every provider but ``anthropic`` needs the ``model``
setting.

``anthropic_base_url`` points the Anthropic provider at an LLM gateway.
``github_host`` names a GitHub Enterprise Server host for ``gh``
(:func:`github_host`, :func:`gh_env`).

These settings are never read from a config file (``file_ok=False``).
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Final
from urllib.parse import urlsplit

from answerable.settings import PROVIDERS, Settings

DEFAULT_GITHUB_HOST: Final = "github.com"

# The variable that turns each provider on in Claude Code.
_PROVIDER_SWITCH: Final[dict[str, str]] = {
    "bedrock": "CLAUDE_CODE_USE_BEDROCK",
    "vertex": "CLAUDE_CODE_USE_VERTEX",
    "foundry": "CLAUDE_CODE_USE_FOUNDRY",
}

# Any of these gives Claude Code AWS credentials for Bedrock.
_AWS_CREDENTIALS: Final = (
    ("AWS_BEARER_TOKEN_BEDROCK",),
    ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"),
    ("AWS_PROFILE",),
    ("AWS_WEB_IDENTITY_TOKEN_FILE", "AWS_ROLE_ARN"),
    ("AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",),
    ("AWS_CONTAINER_CREDENTIALS_FULL_URI",),
)


def _set(environ: Mapping[str, str], name: str) -> bool:
    return bool(environ.get(name, "").strip())


def _truthy(environ: Mapping[str, str], name: str) -> bool:
    return environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def session_env(settings: Settings) -> dict[str, str]:
    """Variables set for every Claude session, over the inherited environment.

    Empty for the Anthropic API without a gateway, so the CLI then sees the
    environment exactly as before.  For another provider its switch is
    ``1`` and the other providers' switches are cleared.
    """
    provider = settings.get_str("provider")
    env: dict[str, str] = {}
    if provider in _PROVIDER_SWITCH:
        for name, switch in _PROVIDER_SWITCH.items():
            env[switch] = "1" if name == provider else ""
    base_url = settings.get_str("anthropic_base_url")
    if base_url:
        env["ANTHROPIC_BASE_URL"] = base_url
    return env


def provider_problems(settings: Settings, environ: Mapping[str, str] | None = None) -> list[str]:
    """Why sessions could not run with *settings* in *environ*; empty if they can.

    Each problem is one sentence that names variables and settings only,
    never their values.
    """
    env = os.environ if environ is None else environ
    provider = settings.get_str("provider")
    problems: list[str] = []
    if provider not in PROVIDERS:  # pragma: no cover - the setting is an enum
        return [f"unknown provider {provider}"]
    if provider != "anthropic":
        if not settings.get_str("model"):
            problems.append(
                f"provider {provider} needs the model setting (input model, --model): "
                f"a model ID that {provider} accepts",
            )
        if settings.get_str("anthropic_base_url"):
            problems.append(
                f"anthropic-base-url works only with provider anthropic, not {provider}",
            )
    if provider == "bedrock":
        if not _set(env, "AWS_REGION"):
            problems.append("provider bedrock needs AWS_REGION in the environment")
        if not _truthy(env, "CLAUDE_CODE_SKIP_BEDROCK_AUTH") and not any(
            all(_set(env, name) for name in group) for group in _AWS_CREDENTIALS
        ):
            problems.append(
                "provider bedrock needs AWS credentials in the environment: "
                "AWS_BEARER_TOKEN_BEDROCK, AWS_ACCESS_KEY_ID with AWS_SECRET_ACCESS_KEY "
                "(as aws-actions/configure-aws-credentials sets them), AWS_PROFILE, "
                "or AWS_WEB_IDENTITY_TOKEN_FILE with AWS_ROLE_ARN",
            )
    elif provider == "vertex":
        for name in ("CLOUD_ML_REGION", "ANTHROPIC_VERTEX_PROJECT_ID"):
            if not _set(env, name):
                problems.append(f"provider vertex needs {name} in the environment")
    elif provider == "foundry" and not (
        _set(env, "ANTHROPIC_FOUNDRY_RESOURCE") or _set(env, "ANTHROPIC_FOUNDRY_BASE_URL")
    ):
        problems.append(
            "provider foundry needs ANTHROPIC_FOUNDRY_RESOURCE or "
            "ANTHROPIC_FOUNDRY_BASE_URL in the environment",
        )
    return problems


def base_url_host(settings: Settings) -> str | None:
    """The gateway's host, for logs; ``None`` without a gateway."""
    url = settings.get_str("anthropic_base_url")
    return urlsplit(url).hostname if url else None


def github_host(settings: Settings, environ: Mapping[str, str] | None = None) -> str:
    """The GitHub host the run talks to: the setting, else ``GH_HOST``, else github.com.

    Lowercase.  Links to this host are the ones Answerable's own text may
    keep.
    """
    env = os.environ if environ is None else environ
    host = settings.get_str("github_host") or env.get("GH_HOST", "").strip()
    return (host or DEFAULT_GITHUB_HOST).lower()


def is_enterprise_server(host: str) -> bool:
    """Whether *host* is a GitHub Enterprise Server, whose tokens gh reads
    from ``GH_ENTERPRISE_TOKEN`` rather than ``GH_TOKEN``."""
    name = host.lower().split(":", 1)[0]
    return name != DEFAULT_GITHUB_HOST and not name.endswith(".ghe.com")


def gh_env(host: str | None, environ: Mapping[str, str] | None = None) -> dict[str, str] | None:
    """The environment for ``gh`` with *host*, or ``None`` to inherit it unchanged.

    Sets ``GH_HOST``.  For an Enterprise Server host without its own token
    variable, passes ``GH_TOKEN`` (or ``GITHUB_TOKEN``) as ``GH_ENTERPRISE_TOKEN``.
    """
    if not host:
        return None
    env = dict(os.environ if environ is None else environ)
    env["GH_HOST"] = host
    if is_enterprise_server(host) and not (
        _set(env, "GH_ENTERPRISE_TOKEN") or _set(env, "GITHUB_ENTERPRISE_TOKEN")
    ):
        token = env.get("GH_TOKEN", "").strip() or env.get("GITHUB_TOKEN", "").strip()
        if token:
            env["GH_ENTERPRISE_TOKEN"] = token
    return env
