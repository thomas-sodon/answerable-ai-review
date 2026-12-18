"""Every setting Answerable reads, and how the layers of values combine.

One table, :data:`SPECS`, declares each setting: its type and default, the
command-line flag, the ``ANSWERABLE_<NAME>`` environment variable, the
GitHub Action input, and whether a config file may set it (``file_ok``).
Adding a setting is one :class:`SettingSpec` entry; the CLI, the loaders and
:class:`Settings` pick it up from there.

Values come in layers, highest first: command line, environment, config file,
profile preset, built-in default (:func:`resolve`).  Every loader returns only
the keys actually present, so a lower layer shows through wherever a higher
one is silent.

Some settings decide where the reviewer reads from or writes to, or whom it
trusts.  Those are never read from a config file (``file_ok=False``): a file
can come from a branch the pull request controls.
"""

from __future__ import annotations

import argparse
import math
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit

from answerable.identity import Actor, normalize_actor
from answerable.rules import glob_problem, parse_exclusions, parse_path_instructions

# "rules" is a list of tables (:mod:`answerable.rules`), parsed by the spec's ``parse``.
SettingType = Literal["int", "bool", "float", "str", "enum", "list", "rules"]

ENV_PREFIX = "ANSWERABLE_"
# Environment variables with a meaning of their own, which no setting may take.
RESERVED_ENV_NAMES = frozenset({"ANSWERABLE_CONFIG", "ANSWERABLE_IGNORE_REPO_CONFIG"})

_TRUE_WORDS = frozenset({"1", "true"})
_FALSE_WORDS = frozenset({"0", "false"})


def validate_repo_path(value: str) -> str | None:
    """Return why *value* is not a plain relative path in a repository, or ``None``."""
    if not value or len(value) > 1024:
        return "not a path of 1 to 1024 characters"
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return "contains a control character"
    if value.startswith("/") or "\\" in value:
        return "not a relative path with forward slashes"
    if any(part in ("", ".", "..") for part in value.split("/")):
        return "has an empty, '.' or '..' part"
    return None


# Reasoning effort levels, as the Agent SDK names them (sdk.Effort).
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
# Where Claude sessions are served from (provider.py sets the CLI up for each).
PROVIDERS = ("anthropic", "bedrock", "vertex", "foundry")

# A finding's severity, lowest first (answerable.noise).
SEVERITIES = ("nit", "suggestion", "bug")
# What a finding is about; the model's answer outside these is "other".
CATEGORIES = (
    "logic", "security", "concurrency", "error-handling", "performance", "data", "api", "test",
    "other",
)
# How sure the verifier is that a finding's defect is real, lowest first.
CONFIDENCES = ("low", "medium", "high")
# What the review does with a finding in code the pull request does not change.
PRE_EXISTING_POLICIES = ("block", "non-blocking", "omit")
# The gate policy's choices (answerable.policy).
ON_ERROR_POLICIES = ("fail", "warn")
RESOLVERS = ("any", "has-reply")
ANSWER_AUTHORS = ("any", "humans", "write-access")

# The values each ``profile`` sets.  A preset sits below the settings file in
# :func:`resolve`: any layer that sets one of these keys wins over it.
PROFILES: dict[str, dict[str, Any]] = {
    "standard": {},
    "quiet": {"min_severity": "bug", "min_confidence": "medium", "max_findings": 5},
    "balanced": {"min_severity": "suggestion", "max_findings": 15},
    "thorough": {"effort": "xhigh"},
}

# Provider IDs include ARNs (``:``, ``/``), Vertex versions (``@``) and
# context-window suffixes (``[...]``).
_MODEL_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@\[\]+-]{0,255}")
_HOST_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_HOST_RE = re.compile(rf"{_HOST_LABEL}(?:\.{_HOST_LABEL})*(?::[0-9]{{1,5}})?")


def validate_non_negative(value: float) -> str | None:
    """Return why *value* is not 0 or more, or ``None``."""
    return "below 0" if value < 0 else None


def validate_model_id(value: str) -> str | None:
    """Return why *value* is not empty or a model ID, or ``None``."""
    if not value or _MODEL_ID_RE.fullmatch(value):
        return None
    return "not a model ID (letters, digits and . _ : / @ [ ] + -, up to 256)"


def validate_host(value: str) -> str | None:
    """Return why *value* is not empty or a host name (with an optional port)."""
    if not value or (len(value) <= 253 and _HOST_RE.fullmatch(value)):
        return None
    return "not a host name such as github.example.com"


def validate_link_hosts(values: list[str]) -> str | None:
    """Return why *values* is not a list of host names (no port), or ``None``."""
    for value in values:
        if ":" in value or validate_host(value):
            return "has an entry that is not a host name such as docs.example.com"
    return None


def validate_categories(values: list[str]) -> str | None:
    """Return why *values* is not a list of finding categories, or ``None``."""
    for value in values:
        if value.lower() not in CATEGORIES:
            return "has an entry that is not one of " + ", ".join(CATEGORIES)
    return None


def validate_globs(values: list[str]) -> str | None:
    """Return why *values* is not a list of path globs, or ``None``."""
    for value in values:
        problem = glob_problem(value)
        if problem:
            return problem
    return None


def login_actor(login: str) -> Actor | None:
    """The account a ``skip_authors`` entry names: a bot's ends in ``[bot]``
    (``app/<slug>`` also works), anything else is a person's."""
    text = login.strip().lower()
    return normalize_actor(text, text.endswith("[bot]") or text.startswith("app/"))


def validate_logins(values: list[str]) -> str | None:
    """Return why *values* is not a list of GitHub logins, or ``None``."""
    for value in values:
        if login_actor(value) is None:
            return "has an entry that is not a login such as dependabot[bot] or octocat"
    return None


def validate_login(value: str) -> str | None:
    """Return why *value* is not empty or one GitHub login, or ``None``."""
    if value and login_actor(value) is None:
        return "is not a login such as my-app[bot] or octocat"
    return None


def validate_labels(values: list[str]) -> str | None:
    """Return why *values* is not a list of label names, or ``None``."""
    for value in values:
        if len(value) > 100 or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
            return "has a label longer than 100 characters or with a control character"
    return None


def validate_branch_globs(values: list[str]) -> str | None:
    """Return why *values* is not a list of branch-name globs, or ``None``."""
    for value in values:
        if len(value) > 255 or any(ord(ch) <= 32 or ord(ch) == 127 for ch in value) or "\\" in value:
            return "has a branch glob with a space, a control character or a backslash"
    return None


# Shortest marker key accepted: a short key can be guessed from the markers it signs.
MIN_MARKER_KEY_CHARS = 16


def validate_marker_key(value: str) -> str | None:
    """Return why *value* is not empty or a usable marker key, or ``None``.  Never quotes it."""
    if not value:
        return None
    if len(value) < MIN_MARKER_KEY_CHARS:
        return f"shorter than {MIN_MARKER_KEY_CHARS} characters"
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return "contains a control character"
    return None


# Most UTF-8 bytes of free-text instructions (a flag, a variable or the settings file).
MAX_INSTRUCTIONS_TEXT_BYTES = 20 * 1024
# The word that turns a file setting off.
FILE_OFF = "off"


def _has_control(value: str, allowed: str = "") -> bool:
    return any((ord(ch) < 32 and ch not in allowed) or ord(ch) == 127 for ch in value)


def validate_instructions_text(value: str) -> str | None:
    """Return why *value* is not usable as review instructions, or ``None``."""
    if len(value.encode("utf-8")) > MAX_INSTRUCTIONS_TEXT_BYTES:
        return f"longer than {MAX_INSTRUCTIONS_TEXT_BYTES // 1024} KB"
    if _has_control(value, "\n\t\r"):
        return "contains a control character"
    return None


def validate_file_setting(value: str) -> str | None:
    """Return why *value* is neither ``off`` nor a plain relative path, or ``None``."""
    return None if value == FILE_OFF else validate_repo_path(value)


def validate_context_paths(values: list[str]) -> str | None:
    """Return why *values* cannot name directories, or ``None``.

    Only the form is checked here; :mod:`answerable.contextdirs` checks each
    directory itself before the review starts.
    """
    for value in values:
        if len(value) > 4096 or _has_control(value) or "`" in value:
            return "has a path longer than 4096 characters, or with a control character or a backtick"
        if value.startswith("~"):
            return "has a path starting with ~, which is not expanded; give an absolute path"
    return None


def validate_export_path(value: str) -> str | None:
    """Return why *value* is not empty or an absolute path to write to, or ``None``.

    Only the form is checked here; :mod:`answerable.exports` checks where the
    path leads before the run starts.
    """
    if not value:
        return None
    if len(value) > 4096 or _has_control(value):
        return "not a path of up to 4096 characters without control characters"
    if not value.startswith("/"):
        return "not an absolute path; give one outside the working directory, such as under $RUNNER_TEMP"
    return None


def validate_language(value: str) -> str | None:
    """Return why *value* is not empty or the name of a language, or ``None``."""
    if len(value) > 64 or not all(ch.isalnum() or ch in " -_().,'" for ch in value):
        return "not a language name such as Japanese or pt-BR (letters, spaces and - _ ( ) . , ')"
    return None


def validate_linters(value: str) -> str | None:
    """Return why *value* is not one line of up to 300 characters, or ``None``."""
    if len(value) > 300 or _has_control(value):
        return "not one line of up to 300 characters"
    return None


def validate_check_name(value: str) -> str | None:
    """Return why *value* is not the name of a check (one line, 1 to 255 characters)."""
    if not value or len(value) > 255 or _has_control(value):
        return "not a check name of 1 to 255 characters on one line"
    return None


def validate_base_url(value: str) -> str | None:
    """Return why *value* is not empty or an http(s) URL without credentials."""
    if not value:
        return None
    if len(value) > 2048 or any(ord(ch) <= 32 or ord(ch) == 127 for ch in value):
        return "not a URL without spaces or control characters"
    parts = urlsplit(value)
    try:
        parts.port  # noqa: B018 - raises on a bad port
    except ValueError:
        return "has a bad port"
    if parts.scheme not in ("https", "http") or not parts.hostname:
        return "not an http or https URL with a host"
    if parts.username is not None or parts.password is not None:
        return "holds credentials; pass the token as ANTHROPIC_AUTH_TOKEN instead"
    if parts.query or parts.fragment:
        return "has a query or fragment"
    return None


@dataclass(frozen=True)
class SettingSpec:
    """One setting.

    ``name`` is the TOML key under ``[review]`` and the attribute of
    :class:`Settings`.  ``input`` is the GitHub Action input that sets it,
    if any.  ``legacy`` marks the eight integer keys read since 0.1, the only
    ones honoured from a config file inside the checkout under GitHub
    Actions.  ``aliases`` are extra flags that set a fixed value, such as
    ``--skip-verification`` for ``--no-verify-findings``.  A ``secret``
    value is never shown (:meth:`Settings.__repr__`).  A ``rules`` setting
    is parsed by ``parse``.  With ``cli=False`` only a settings file sets
    it: it has no flag and no environment variable.
    """

    name: str
    type: SettingType
    default: Any
    help: str
    file_ok: bool = True
    input: str | None = None
    choices: tuple[str, ...] = ()
    aliases: tuple[tuple[str, Any], ...] = ()
    legacy: bool = False
    validate: Callable[[Any], str | None] | None = None
    metavar: str | None = None
    secret: bool = False
    parse: Callable[[Any], Any] | None = None
    cli: bool = True

    @property
    def flag(self) -> str:
        return "--" + self.name.replace("_", "-")

    @property
    def env(self) -> str:
        return ENV_PREFIX + self.name.upper()


SPECS: tuple[SettingSpec, ...] = (
    # -- The eight legacy keys (answerable.toml [review] since 0.1) ----------
    SettingSpec(
        "max_diff_chars", "int", 80_000, legacy=True, input="max-diff-chars",
        help="Diff characters sent to the model before truncation",
    ),
    SettingSpec(
        "max_files", "int", 50, legacy=True, input="max-files",
        help="Files included from the diff",
    ),
    SettingSpec(
        "max_shards", "int", 1, legacy=True, input="max-shards",
        help=(
            "Review a diff too large for one review in up to this many parts, "
            "each within --max-diff-chars/--max-files, instead of dropping "
            "its largest files (1 = off)"
        ),
    ),
    SettingSpec(
        "gh_timeout", "int", 30, legacy=True, input="gh-timeout",
        help="Timeout in seconds for each gh call",
    ),
    SettingSpec(
        "require_comment_replies", "bool", False, legacy=True,
        help=(
            "Check-only: skip the diff review and exit 1 if any of the "
            "reviewer's own findings (inline or overflow) lack a reply. "
            "Ignored from files and the environment when --mode is given"
        ),
    ),
    SettingSpec(
        "verify_findings", "bool", True, legacy=True, input="verify-findings",
        aliases=(("--skip-verification", False),),
        help=(
            "Run the adversarial verification pass that drops findings a "
            "fresh session refutes (--skip-verification = --no-verify-findings)"
        ),
    ),
    SettingSpec(
        "dedupe_findings", "bool", True, legacy=True, input="dedupe-findings",
        aliases=(("--skip-dedupe", False),),
        help=(
            "Run the session that drops findings repeating feedback already "
            "on the PR (--skip-dedupe = --no-dedupe-findings)"
        ),
    ),
    SettingSpec(
        "resolve_fixed_threads", "bool", True, legacy=True, input="resolve-fixed-threads",
        aliases=(("--skip-resolve-fixed", False),),
        help=(
            "Run the session that resolves the reviewer's open threads whose "
            "defect is no longer in the current code "
            "(--skip-resolve-fixed = --no-resolve-fixed-threads)"
        ),
    ),
    # -- Config sources (flags and environment only) --------------------------
    SettingSpec(
        "config_source", "enum", "local", file_ok=False, input="config",
        choices=("local", "default-branch"),
        help=(
            "Where the settings file comes from: 'local' (ANSWERABLE_CONFIG, "
            "else ./answerable.toml) or 'default-branch' (--config-path read "
            "from the repository's default branch at one commit)"
        ),
    ),
    SettingSpec(
        "config_path", "str", "answerable.toml", file_ok=False, input="config-path",
        validate=validate_repo_path, metavar="PATH",
        help="Path of the settings file on the default branch",
    ),
    # -- Report ---------------------------------------------------------------
    SettingSpec(
        "job_summary", "bool", True, input="job-summary",
        help="Write a summary of the run to $GITHUB_STEP_SUMMARY when it is set",
    ),
    # -- Output safety ----------------------------------------------------------
    SettingSpec(
        "allowed_link_domains", "list", [], input="allowed-link-domains",
        validate=validate_link_hosts, metavar="HOSTS",
        help=(
            "Hosts, besides the GitHub host, that links in posted model text may "
            "point to; links to any other host become code (comma or newline separated)"
        ),
    ),
    SettingSpec(
        "sensitive_paths", "list", [], input="sensitive-paths", validate=validate_globs,
        metavar="GLOBS",
        help=(
            "Path globs added to the built-in sensitive paths (workflows, actions, "
            "settings and instruction files, CODEOWNERS, .gitattributes, .gitmodules, "
            "lockfiles) (comma or newline separated)"
        ),
    ),
    SettingSpec(
        "sensitive_paths_policy", "enum", "flag", input="sensitive-paths-policy",
        choices=("flag", "off"),
        help=(
            "'flag' lists the sensitive files a pull request changes in the job "
            "summary and warns once; 'off' does not"
        ),
    ),
    # -- Diff scope -------------------------------------------------------------
    SettingSpec(
        "include_paths", "list", [], input="include-paths", validate=validate_globs,
        metavar="GLOBS",
        help=(
            "Review only the files matching one of these path globs (empty = every "
            "file) (comma or newline separated)"
        ),
    ),
    SettingSpec(
        "exclude_paths", "list", [], input="exclude-paths", validate=validate_globs,
        metavar="GLOBS",
        help="Leave the files matching these path globs out of the review (comma or newline separated)",
    ),
    SettingSpec(
        "gitattributes_filter", "enum", "off", input="gitattributes-filter",
        choices=("off", "generated"),
        help=(
            "'generated' leaves out the files the default branch's root .gitattributes "
            "marks linguist-generated; 'off' does not"
        ),
    ),
    # -- Skip rules (review mode only) ---------------------------------------
    SettingSpec(
        "skip_drafts", "bool", False, input="skip-drafts",
        help="Skip the review of a draft pull request (exit 0, result skipped)",
    ),
    SettingSpec(
        "skip_authors", "list", [], input="skip-authors", validate=validate_logins,
        metavar="LOGINS",
        help=(
            "Skip the review when the pull request's author and every commit's author "
            "and committer are among these logins, such as dependabot[bot], and every "
            "commit is verified (comma or newline separated)"
        ),
    ),
    SettingSpec(
        "skip_labels", "list", [], input="skip-labels", validate=validate_labels,
        metavar="LABELS",
        help="Skip the review when the pull request has one of these labels (comma or newline separated)",
    ),
    SettingSpec(
        "require_labels", "list", [], input="require-labels", validate=validate_labels,
        metavar="LABELS",
        help=(
            "Skip the review unless the pull request has one of these labels "
            "(empty = no label needed) (comma or newline separated)"
        ),
    ),
    SettingSpec(
        "base_branches", "list", [], input="base-branches", validate=validate_branch_globs,
        metavar="GLOBS",
        help=(
            "Skip the review unless the pull request's base branch matches one of these "
            "globs (empty = any branch) (comma or newline separated)"
        ),
    ),
    # -- Findings and noise (answerable.noise) ---------------------------------
    SettingSpec(
        "profile", "enum", "standard", input="profile", choices=tuple(PROFILES),
        help=(
            "A preset: 'standard' (none), 'quiet' (min-severity bug, min-confidence "
            "medium, max-findings 5), 'balanced' (min-severity suggestion, max-findings "
            "15) or 'thorough' (effort xhigh). A setting given anywhere wins over it"
        ),
    ),
    SettingSpec(
        "min_severity", "enum", "nit", input="min-severity", choices=SEVERITIES,
        help="Post only findings of this severity or higher",
    ),
    SettingSpec(
        "min_confidence", "enum", "low", input="min-confidence", choices=CONFIDENCES,
        help=(
            "Post only findings the verifier is at least this sure of; bugs, and "
            "findings with no confidence (verification off or no verdict), are posted"
        ),
    ),
    SettingSpec(
        "ignore_categories", "list", [], input="ignore-categories",
        validate=validate_categories, metavar="CATEGORIES",
        help=(
            "Finding categories not to post, such as performance,test; bugs are "
            "always posted (comma or newline separated)"
        ),
    ),
    SettingSpec(
        "pre_existing", "enum", "block", input="pre-existing", choices=PRE_EXISTING_POLICIES,
        help=(
            "Findings in code the pull request does not change: 'block' posts them like "
            "any other, 'non-blocking' posts them without failing the review, 'omit' "
            "does not post them"
        ),
    ),
    SettingSpec(
        "max_findings", "int", 0, input="max-findings", validate=validate_non_negative,
        metavar="N",
        help=(
            "Most new findings posted per run (0 = no limit); bugs are always posted, "
            "and the lowest severities are left out first"
        ),
    ),
    SettingSpec(
        "agent_prompt", "bool", False, input="agent-prompt",
        help="Add a collapsed 'Prompt for AI agents' block to each finding comment",
    ),
    # -- Claude sessions --------------------------------------------------------
    SettingSpec(
        "model", "str", "", input="model", validate=validate_model_id, metavar="MODEL",
        help=(
            "Model ID for every session (empty = the built-in model with provider "
            "anthropic; required with any other provider)"
        ),
    ),
    SettingSpec(
        "fallback_model", "str", "", input="fallback-model", validate=validate_model_id,
        metavar="MODEL",
        help="Model Claude Code switches to when the model is overloaded or unavailable (empty = none)",
    ),
    SettingSpec(
        "light_model", "str", "", input="light-model", validate=validate_model_id, metavar="MODEL",
        help="Model for the dedupe session only (empty = the model)",
    ),
    SettingSpec(
        "effort", "enum", "high", input="effort", choices=EFFORT_LEVELS,
        help="Reasoning effort for every session",
    ),
    SettingSpec(
        "max_turns", "int", 0, input="max-turns", validate=validate_non_negative, metavar="N",
        help="Most turns per session (0 = no limit)",
    ),
    SettingSpec(
        "max_cost_usd", "float", 0.0, input="max-cost-usd", validate=validate_non_negative,
        metavar="USD",
        help="Most estimated cost of all sessions of the run, in US dollars (0 = no limit)",
    ),
    SettingSpec(
        "session_timeout_minutes", "int", 0, input="session-timeout-minutes",
        validate=validate_non_negative, metavar="N",
        help="Most minutes per session (0 = no limit)",
    ),
    # -- Provider and hosts (flags and environment only) ------------------------
    SettingSpec(
        "provider", "enum", "anthropic", file_ok=False, input="provider", choices=PROVIDERS,
        help="Where sessions are served from; every provider but anthropic needs --model",
    ),
    SettingSpec(
        "anthropic_base_url", "str", "", file_ok=False, input="anthropic-base-url",
        validate=validate_base_url, metavar="URL",
        help="Base URL of an LLM gateway in front of the Anthropic API (provider anthropic)",
    ),
    SettingSpec(
        "github_host", "str", "", file_ok=False, input="github-host", validate=validate_host,
        metavar="HOST",
        help="GitHub host for gh, such as a GitHub Enterprise Server (empty = GH_HOST, else github.com)",
    ),
    # -- Markers and tampering -------------------------------------------------
    SettingSpec(
        "marker_key", "str", "", file_ok=False, input="marker-key", secret=True,
        validate=validate_marker_key, metavar="KEY",
        help=(
            "Secret key that signs the marker on each review (HMAC-SHA256); "
            "pass it in both modes. Empty: markers are not signed, and nothing "
            "that needs a signed marker is relaxed"
        ),
    ),
    SettingSpec(
        "tamper_check", "enum", "warn", input="tamper-check", choices=("warn", "fail"),
        help=(
            "What the replies check does when the reviewer's reviews or comments were "
            "edited by someone else, or inline comments or overflow findings were deleted "
            "from one of its reviews (a deleted reply on a thread is not noticed): "
            "'warn' (once) or 'fail'"
        ),
    ),
    # -- Carry-forward and comment commands (answerable.carry, answerable.commands)
    SettingSpec(
        "full_review", "bool", False, input="full-review",
        help=(
            "Always review the diff afresh: never carry the verdict of the last "
            "complete review of the same diff forward"
        ),
    ),
    SettingSpec(
        "review_check_name", "str", "review", input="review-check-name",
        validate=validate_check_name, metavar="NAME",
        help="Name of the review check that the /answerable review comment command re-runs",
    ),
    SettingSpec(
        "replies_check_name", "str", "replies", input="replies-check-name",
        validate=validate_check_name, metavar="NAME",
        help="Name of the replies check that the /answerable recheck comment command re-runs",
    ),
    # -- Gate policy (answerable.policy) ----------------------------------------
    SettingSpec(
        "fail_on", "enum", "nit", input="fail-on", choices=SEVERITIES,
        help=(
            "Lowest severity that fails the check: of a finding the review posts, and "
            "of an unanswered finding in replies mode"
        ),
    ),
    SettingSpec(
        "fail_on_new_findings", "bool", True, input="fail-on-new-findings",
        help=(
            "Fail the review when it posts a blocking finding. Off: the review passes "
            "after posting; errors still fail it"
        ),
    ),
    SettingSpec(
        "observe", "bool", False, input="observe",
        help=(
            "Never fail on findings or an incomplete review, in any mode; the result "
            "says observe-would-fail instead. Errors still fail, and so does a replies "
            "check at a head commit a fork's pull request shares with one from this "
            "repository"
        ),
    ),
    SettingSpec(
        "on_error", "enum", "fail", input="on-error", choices=ON_ERROR_POLICIES,
        help=(
            "'warn': a review that could not run because of an Anthropic credential, "
            "credit or quota error, or because GitHub failed while the pull request "
            "was read, passes with a warning. Never in replies mode"
        ),
    ),
    SettingSpec(
        "fail_on_incomplete", "bool", False, input="fail-on-incomplete",
        help=(
            "Fail the review when it did not read the whole diff or a pass after it "
            "stopped at a cap"
        ),
    ),
    SettingSpec(
        "resolvers", "enum", "any", input="resolvers", choices=RESOLVERS,
        help=(
            "'has-reply': a resolved or outdated finding thread counts as answered "
            "only with a reply; 'any': resolving it is enough"
        ),
    ),
    SettingSpec(
        "answer_authors", "enum", "any", input="answer-authors", choices=ANSWER_AUTHORS,
        help=(
            "Whose replies and acknowledgements answer a finding: 'any', 'humans' (no "
            "bots), or 'write-access' (people with push access, and the bot-login bot)"
        ),
    ),
    SettingSpec(
        "bot_login", "str", "", file_ok=False, input="bot-login", validate=validate_login,
        metavar="LOGIN",
        help=(
            "The one bot (such as my-app[bot]) whose replies count under "
            "answer-authors write-access"
        ),
    ),
    # -- Team instructions and context (answerable.instructions) --------------
    SettingSpec(
        "review_instructions", "str", "", input="review-instructions",
        validate=validate_instructions_text, metavar="TEXT",
        help=(
            "The team's review instructions, for the review and verification "
            "sessions (free text, up to 20 KB; never split)"
        ),
    ),
    SettingSpec(
        "instructions_file", "str", "REVIEW.md", input="instructions-file",
        validate=validate_file_setting, metavar="PATH",
        help=(
            "File of review instructions read from the default branch, up to 20 KB; "
            "the default also tries .github/answerable/REVIEW.md ('off' = none)"
        ),
    ),
    SettingSpec(
        "learnings_file", "str", ".github/answerable/learnings.md", input="learnings-file",
        validate=validate_file_setting, metavar="PATH",
        help=(
            "File of known non-defects and team decisions read from the default "
            "branch, up to 20 KB ('off' = none)"
        ),
    ),
    SettingSpec(
        "path_instructions", "rules", [], cli=False, parse=parse_path_instructions,
        help=(
            "Instructions for the files matching some globs: [[review.path_instructions]] "
            "tables with paths, instructions and an optional id (settings file only)"
        ),
    ),
    SettingSpec(
        "exclusions", "rules", [], input="exclusions", parse=parse_exclusions, metavar="TEXT",
        help=(
            "What the review should not report, one per line; '[id] text' gives one "
            "an id, else they are E1, E2, ... The verifier may refute a finding citing one"
        ),
    ),
    SettingSpec(
        "agent_guidelines", "enum", "off", input="agent-guidelines",
        choices=("off", "default-branch"),
        help=(
            "'default-branch' shows the review and verification sessions AGENTS.md, "
            "CLAUDE.md and .github/copilot-instructions.md from the default branch, "
            "as background"
        ),
    ),
    SettingSpec(
        "linked_issues", "enum", "off", input="linked-issues", choices=("off", "on"),
        help=(
            "'on' shows the review and verification sessions the issues in this "
            "repository that the pull request says it closes"
        ),
    ),
    SettingSpec(
        "language", "str", "", input="language", validate=validate_language,
        metavar="LANGUAGE",
        help=(
            "Language the model writes the summary, findings and reasons in, such as "
            "Japanese (empty = English)"
        ),
    ),
    SettingSpec(
        "linters", "str", "", input="linters", validate=validate_linters, metavar="TEXT",
        help=(
            "The linters, formatters and type checkers the project runs, whose findings "
            "the review leaves to them, such as 'ruff and mypy' (one line)"
        ),
    ),
    # -- Context directories (flags and environment only) ----------------------
    SettingSpec(
        "context_paths", "list", [], file_ok=False, input="context-paths",
        validate=validate_context_paths, metavar="DIRS",
        help=(
            "Directories outside the working directory that the sessions may also read, "
            "such as a checkout of a shared library (comma or newline separated)"
        ),
    ),
    SettingSpec(
        "context_paths_on_forks", "bool", False, file_ok=False, input="context-paths-on-forks",
        help="Give the sessions context-paths for pull requests from forks too",
    ),
    # -- Safety (flags and environment only) ---------------------------------
    SettingSpec(
        "allow_credentials_in_checkout", "bool", False, file_ok=False,
        input="allow-credentials-in-checkout",
        help=(
            "Run even when credentials are readable in the working directory, "
            "where the model can read them (unsafe)"
        ),
    ),
    # -- Exports (flags and environment only; answerable.exports) --------------
    SettingSpec(
        "findings_file", "str", "", file_ok=False, input="findings-file",
        validate=validate_export_path, metavar="PATH",
        help=(
            "Write every finding of the review, and what became of it, to this JSON "
            "file: an absolute path outside the working directory (empty = none)"
        ),
    ),
    SettingSpec(
        "sarif_file", "str", "", file_ok=False, input="sarif-file",
        validate=validate_export_path, metavar="PATH",
        help=(
            "Write the review's standing findings to this SARIF 2.1.0 file, for code "
            "scanning: an absolute path outside the working directory (empty = none)"
        ),
    ),
    SettingSpec(
        "debug_transcript_dir", "str", "", file_ok=False, input="debug-transcript-dir",
        validate=validate_export_path, metavar="DIR",
        help=(
            "Write each Claude session's messages to a JSONL file in this directory, "
            "for debugging: an absolute path outside the working directory. The files "
            "hold code and pull request text (empty = none)"
        ),
    ),
)

SPEC_BY_NAME: dict[str, SettingSpec] = {spec.name: spec for spec in SPECS}
LEGACY_KEYS: tuple[str, ...] = tuple(spec.name for spec in SPECS if spec.legacy)
# Every ANSWERABLE_* variable a setting reads (tests clear them all).
ENV_NAMES: tuple[str, ...] = tuple(spec.env for spec in SPECS if spec.cli)


def _check_table(specs: Sequence[SettingSpec]) -> None:
    """Fail at import if the table is inconsistent."""
    names = [spec.name for spec in specs]
    if len(set(names)) != len(names):
        raise AssertionError("duplicate setting name")
    flags = [spec.flag for spec in specs if spec.cli] + [
        alias for spec in specs for alias, _ in spec.aliases
    ]
    if len(set(flags)) != len(flags):
        raise AssertionError("duplicate setting flag")
    clash = RESERVED_ENV_NAMES & {spec.env for spec in specs if spec.cli}
    if clash:
        raise AssertionError(f"setting env name clashes with {sorted(clash)}")
    for spec in specs:
        if not re.fullmatch(r"[a-z][a-z0-9_]*", spec.name):
            raise AssertionError(f"bad setting name {spec.name!r}")
        if (spec.type == "enum") != bool(spec.choices):
            raise AssertionError(f"{spec.name}: choices go with enum settings only")
        if (spec.type == "rules") != (spec.parse is not None):
            raise AssertionError(f"{spec.name}: parse goes with rules settings only")
        if not spec.cli and (spec.input or spec.aliases or not spec.file_ok):
            raise AssertionError(f"{spec.name}: a file-only setting has no input or alias")
        coerce(spec, spec.default, origin="python")


def _check_profiles(specs: Sequence[SettingSpec], profiles: Mapping[str, Mapping[str, Any]]) -> None:
    """Fail at import if a profile sets anything but valid values of settings a file may set."""
    by_name = {spec.name: spec for spec in specs}
    choices = by_name["profile"].choices if "profile" in by_name else ()
    if set(choices) != set(profiles):
        raise AssertionError("the profile setting's choices are not the profiles")
    for profile, preset in profiles.items():
        for name, value in preset.items():
            target = by_name.get(name)
            if target is None or not target.file_ok or name == "profile":
                raise AssertionError(f"profile {profile} sets {name!r}, which it may not")
            coerce(target, value, origin="python")


# ---------------------------------------------------------------------------
# Values
# ---------------------------------------------------------------------------


def split_list(raw: str) -> list[str]:
    """Split a raw list value on newlines and commas; strip; drop blanks."""
    return [item.strip() for item in re.split(r"[\n,]", raw) if item.strip()]


def coerce(spec: SettingSpec, value: Any, *, origin: str) -> Any:
    """Return *value* as *spec*'s type, or raise :class:`ValueError` saying why not.

    *origin* is ``"toml"``, ``"env"``, ``"cli"`` or ``"python"``.  Strings
    from the environment and the command line are parsed; TOML and Python
    values must already have the right type, except that an integer setting
    takes a numeric string and a boolean takes 0 or 1, as files written for
    0.1 do.  The reason never quotes the value.
    """
    kind = spec.type
    result: Any
    if kind == "bool":
        if isinstance(value, bool):
            result = value
        elif isinstance(value, int) and value in (0, 1):
            result = bool(value)
        elif isinstance(value, str) and origin in ("env", "cli"):
            word = value.strip().lower()
            if word in _TRUE_WORDS:
                result = True
            elif word in _FALSE_WORDS:
                result = False
            else:
                raise ValueError("not true, false, 1 or 0")
        else:
            raise ValueError("not true, false, 1 or 0")
    elif kind == "int":
        if isinstance(value, bool):
            raise ValueError("not an integer")
        if isinstance(value, int):
            result = value
        elif isinstance(value, str):
            try:
                result = int(value.strip())
            except ValueError:
                raise ValueError("not an integer") from None
        else:
            raise ValueError("not an integer")
    elif kind == "float":
        if isinstance(value, bool):
            raise ValueError("not a number")
        if isinstance(value, int | float):
            result = float(value)
        elif isinstance(value, str):
            try:
                result = float(value.strip())
            except ValueError:
                raise ValueError("not a number") from None
        else:
            raise ValueError("not a number")
        if not math.isfinite(result):
            raise ValueError("not a finite number")
    elif kind in ("str", "enum"):
        if not isinstance(value, str):
            raise ValueError("not text")
        result = value.strip()
        if kind == "enum" and result not in spec.choices:
            raise ValueError("not one of " + ", ".join(spec.choices))
    elif kind == "rules":
        assert spec.parse is not None  # checked at import
        result = spec.parse(value)
    elif kind == "list":
        if isinstance(value, str):
            result = split_list(value)
        elif isinstance(value, list | tuple) and all(isinstance(item, str) for item in value):
            result = [item.strip() for item in value if item.strip()]
        else:
            raise ValueError("not a list of strings")
    else:  # pragma: no cover - the table is checked at import
        raise ValueError(f"unknown type {kind}")
    if spec.validate is not None:
        problem = spec.validate(result)
        if problem:
            raise ValueError(problem)
    return result


def _legacy_value(spec: SettingSpec, value: Any) -> Any:
    """*value* as 0.1 and 0.2 read a legacy key, or ``None`` when they did not.

    They read the eight legacy keys with ``int()``: a numeric string, a float
    (truncated) and a boolean all worked, and for the four booleans any
    non-zero integer meant true.  Values :func:`coerce` refuses but ``int()``
    took are still read so, with a warning that the form is deprecated.
    """
    try:
        number = int(value.strip() if isinstance(value, str) else value)
    except (TypeError, ValueError, OverflowError):
        return None
    try:
        return coerce(spec, bool(number) if spec.type == "bool" else number, origin="python")
    except ValueError:
        return None


def _legacy_hint(spec: SettingSpec) -> str:
    return "write true or false" if spec.type == "bool" else "write an integer"


def _is_blank(value: Any) -> bool:
    return isinstance(value, str) and not value.strip()


def display_key(key: object) -> str:
    """A config key as it may appear in a log line, annotation or summary:
    letters, digits, ``_`` and ``-`` only (no dot, so never a link), at most
    64 characters."""
    text = re.sub(r"[^A-Za-z0-9_\-]", "?", str(key))
    return text[:64] + ("..." if len(text) > 64 else "")


def values_from_file(
    section: Mapping[str, Any],
    *,
    restricted: bool = False,
    ignored: list[str] | None = None,
    deprecated: list[str] | None = None,
) -> dict[str, Any]:
    """Return the settings present in a config file's ``[review]`` table.

    Unknown keys, values of the wrong type, keys a file may not set
    (``file_ok=False``) and, with *restricted* (a file inside the checkout
    under GitHub Actions), every key but the legacy eight are left out and
    named in *ignored*.  A blank string counts as absent.  A legacy key in a
    form only earlier versions took (:func:`_legacy_value`) is read as they
    read it and named in *deprecated*.
    """
    result: dict[str, Any] = {}
    for key, raw in section.items():
        spec = SPEC_BY_NAME.get(key) if isinstance(key, str) else None
        reason: str | None = None
        if spec is None:
            reason = "unknown setting"
        elif not spec.file_ok:
            reason = "only read from flags and the environment"
        elif restricted and not spec.legacy:
            reason = "the file is in the checkout"
        elif _is_blank(raw):
            continue
        else:
            try:
                result[spec.name] = coerce(spec, raw, origin="toml")
            except ValueError as exc:
                legacy = _legacy_value(spec, raw) if spec.legacy else None
                if legacy is None:
                    reason = str(exc)
                else:
                    result[spec.name] = legacy
                    if deprecated is not None:
                        deprecated.append(f"{display_key(key)} ({_legacy_hint(spec)})")
        if reason and ignored is not None:
            ignored.append(f"{display_key(key)} ({reason})")
    return result


def values_from_env(
    environ: Mapping[str, str],
    *,
    ignored: list[str] | None = None,
    deprecated: list[str] | None = None,
) -> dict[str, Any]:
    """Return the settings present in ``ANSWERABLE_<NAME>`` variables.

    Blank values count as absent; invalid ones are left out and named in
    *ignored*.  A setting only a file sets (``cli=False``) has no variable.
    A legacy key in a form only earlier versions took, such as ``2`` for a
    boolean (:func:`_legacy_value`), is read as they read it and named in
    *deprecated*.
    """
    result: dict[str, Any] = {}
    for spec in SPECS:
        if not spec.cli:
            continue
        raw = environ.get(spec.env)
        if raw is None or not raw.strip():
            continue
        try:
            result[spec.name] = coerce(spec, raw, origin="env")
        except ValueError as exc:
            legacy = _legacy_value(spec, raw) if spec.legacy else None
            if legacy is None:
                if ignored is not None:
                    ignored.append(f"{spec.env} ({exc})")
                continue
            result[spec.name] = legacy
            if deprecated is not None:
                deprecated.append(f"{spec.env} ({_legacy_hint(spec)})")
    return result


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Add one flag per setting (and its aliases), every default ``None``.

    ``None`` means "not given", so the lower layers show through.  Booleans
    get ``--name/--no-name``; lists take one raw string, split later.  A
    setting only a file sets (``cli=False``) gets no flag.
    """
    for spec in SPECS:
        if not spec.cli:
            continue
        if spec.type == "bool":
            parser.add_argument(
                spec.flag, dest=spec.name, default=None,
                action=argparse.BooleanOptionalAction, help=spec.help,
            )
        elif spec.type == "enum":
            parser.add_argument(
                spec.flag, dest=spec.name, default=None, choices=spec.choices, help=spec.help,
            )
        else:
            parser.add_argument(
                spec.flag, dest=spec.name, default=None, metavar=spec.metavar,
                type=int if spec.type == "int" else str, help=spec.help,
            )
        for alias, value in spec.aliases:
            parser.add_argument(
                alias, dest=spec.name, default=None, action="store_const", const=value,
                help=argparse.SUPPRESS,
            )


def values_from_args(namespace: argparse.Namespace) -> tuple[dict[str, Any], list[str]]:
    """Return ``(values, problems)`` for the settings given on the command line.

    *problems* are ``"--flag: reason"`` lines for values that fail
    validation; the caller turns them into a usage error.
    """
    values: dict[str, Any] = {}
    problems: list[str] = []
    for spec in SPECS:
        raw = getattr(namespace, spec.name, None)
        if raw is None or _is_blank(raw):
            continue
        try:
            values[spec.name] = coerce(spec, raw, origin="cli")
        except ValueError as exc:
            problems.append(f"{spec.flag}: {exc}")
    return values, problems


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------


class Settings:
    """Resolved values for every setting in :data:`SPECS`.

    Read a value as an attribute (``settings.max_files``) or with a typed
    getter (``settings.get_int("max_files")``), which also checks that the
    setting has that type.  :meth:`source` says which layer gave it:
    ``"cli"``, ``"env"``, ``"file"``, ``"config"`` (file or environment,
    from a loader that merges both), ``"profile"``, ``"default"`` or
    ``"override"`` (set in Python).
    """

    __slots__ = ("_sources", "_values")
    _values: dict[str, Any]
    _sources: dict[str, str]

    def __init__(
        self,
        values: Mapping[str, Any] | None = None,
        sources: Mapping[str, str] | None = None,
    ) -> None:
        resolved: dict[str, Any] = {}
        origin: dict[str, str] = {}
        for spec in SPECS:
            default = spec.default
            resolved[spec.name] = list(default) if isinstance(default, list) else default
            origin[spec.name] = "default"
        for name, value in (values or {}).items():
            known = SPEC_BY_NAME.get(name)
            if known is None:
                raise KeyError(f"unknown setting {name!r}")
            resolved[name] = coerce(known, value, origin="python")
            origin[name] = (sources or {}).get(name, "override")
        object.__setattr__(self, "_values", resolved)
        object.__setattr__(self, "_sources", origin)

    @classmethod
    def defaults(cls) -> Settings:
        return cls()

    def replace(self, **values: Any) -> Settings:
        """A copy with *values* set (source ``"override"``)."""
        merged = dict(self._values)
        sources = dict(self._sources)
        for name, value in values.items():
            merged[name] = value
            sources[name] = "override"
        return Settings(merged, sources)

    def __getattr__(self, name: str) -> Any:
        values = object.__getattribute__(self, "_values")
        if name in values:
            return values[name]
        raise AttributeError(name)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("Settings is read-only; use replace()")

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Settings) and self._values == other._values

    def __hash__(self) -> int:
        return hash(tuple(sorted((k, repr(v)) for k, v in self._values.items())))

    def __repr__(self) -> str:
        changed = {
            k: ("***" if SPEC_BY_NAME[k].secret and v else v)
            for k, v in self._values.items() if self._sources[k] != "default"
        }
        return f"Settings({changed!r})"

    def get(self, name: str) -> Any:
        if name not in self._values:
            raise KeyError(f"unknown setting {name!r}")
        return self._values[name]

    def source(self, name: str) -> str:
        if name not in self._sources:
            raise KeyError(f"unknown setting {name!r}")
        return self._sources[name]

    def _typed(self, name: str, *kinds: SettingType) -> Any:
        spec = SPEC_BY_NAME.get(name)
        if spec is None:
            raise KeyError(f"unknown setting {name!r}")
        if spec.type not in kinds:
            raise TypeError(f"setting {name!r} is {spec.type}, not {'/'.join(kinds)}")
        return self._values[name]

    def get_int(self, name: str) -> int:
        return int(self._typed(name, "int"))

    def get_bool(self, name: str) -> bool:
        return bool(self._typed(name, "bool"))

    def get_float(self, name: str) -> float:
        return float(self._typed(name, "float"))

    def get_str(self, name: str) -> str:
        return str(self._typed(name, "str", "enum"))

    def get_list(self, name: str) -> list[str]:
        return list(self._typed(name, "list"))

    def get_rules(self, name: str) -> list[dict[str, Any]]:
        """A ``rules`` setting: a list of dicts (:mod:`answerable.rules`)."""
        return [dict(entry) for entry in self._typed(name, "rules")]

    def as_dict(self) -> dict[str, Any]:
        return dict(self._values)


def resolve(layers: Iterable[tuple[str, Mapping[str, Any] | None]]) -> Settings:
    """Combine *layers*, given lowest first, over the built-in defaults.

    Each layer is ``(source name, values)``; a later layer wins wherever it
    has a key.  The usual order is ``profile``, ``file``, ``env``, ``cli``
    (a loader that merges file and environment passes one ``config`` layer).

    The ``profile`` the layers choose (:data:`PROFILES`) fills in, with
    source ``"profile"``, each of its keys that no layer sets.  A profile
    preset therefore loses to a value set in the file, even when the
    profile itself was chosen on the command line.
    """
    values: dict[str, Any] = {}
    sources: dict[str, str] = {}
    for source, layer in layers:
        for name, value in (layer or {}).items():
            values[name] = value
            sources[name] = source
    chosen = values.get("profile")
    preset = PROFILES.get(chosen.strip(), {}) if isinstance(chosen, str) else {}
    for name, value in preset.items():
        if name not in values:
            values[name] = value
            sources[name] = "profile"
    return Settings(values, sources)


_check_table(SPECS)
_check_profiles(SPECS, PROFILES)
