#!/usr/bin/env python3
"""CLI entry point for AI code review of pull requests.

Usage:
    answerable --repo owner/repo --pr 42 [--dry-run]
    answerable --repo owner/repo --pr 42 --mode replies
    answerable --repo owner/repo --pr 42 --no-verify-findings
    answerable --repo owner/repo --pr 42 --no-dedupe-findings
    answerable --repo owner/repo --pr 42 --no-resolve-fixed-threads
    answerable --repo owner/repo --pr 42 --config-source default-branch
    answerable --repo owner/repo --mode command      # an issue_comment command
    answerable --local [--base REF] [--uncommitted] [--json]

Every setting is listed in :mod:`answerable.settings`.  Values come from, in
order of precedence: the command line, ``ANSWERABLE_<NAME>`` environment
variables, the settings file, then built-in defaults.  The settings file is
``ANSWERABLE_CONFIG`` or ``./answerable.toml``, or with ``--config-source
default-branch`` the repository's default branch's ``answerable.toml``, read
through the API at one commit (:mod:`answerable.config`).

Findings are adversarially verified before posting: a second agent session,
fresh and sharing none of the reviewer's context, tries to disprove each one,
and findings it refutes are dropped. ``--no-verify-findings`` (alias
``--skip-verification``) posts the reviewer's findings unverified.

A further fresh session then compares the surviving findings with feedback
already on the PR — review threads, review summaries, and conversation comments
from humans, other agents, or earlier runs — and drops any that repeat it. A
bug that repeats a *resolved* thread is still broken, so that thread gets a
reply saying the defect persists and is unresolved instead.
``--no-dedupe-findings`` (``--skip-dedupe``) turns that pass off.

Another fresh session checks the reviewer's open review threads against the
current code. Threads whose defect is gone are resolved, with a reply saying
why; threads this run's findings match again are never resolved as fixed. When unsure,
the thread stays open. It also checks the reason of a "disputed: <reason>" answer:
the thread is resolved if the reason holds, and gets a reply, after which it needs
another answer, if the code contradicts it. ``--skip-resolve-fixed`` turns that
pass off.

Exits 1 whenever the reviewer produces a comment — i.e. a finding of any
severity (bug, suggestion, or nit) is newly posted, or a bug is flagged as
persisting on one of the reviewer's own resolved threads — so the PR is
blocked until those comments are addressed. A finding is not posted when an
open issue labelled ``ai-review`` names its file and has the same title, and
the reviewer or someone with write access (not the PR's author) opened it.
When someone with write access replies "Could not prove this defect" (or
"bug") on one of the reviewer's own open threads and a later review finds it
again, it becomes such an issue instead. Findings held back by an issue,
escalated to one, or matching an existing review thread are not freshly produced and do not
affect the exit code, and neither do threads resolved as fixed. Infrastructure failures (API errors, SDK crashes) also
exit 1 so CI surfaces broken review runs, and so do a session calling a tool it
was not given (a few refused calls to ``StructuredOutput`` aside) and an answer from Claude that is unusable twice in a row.

With ``--mode replies`` (or ``--require-comment-replies``) the diff review and posting are skipped
entirely: the run becomes a read-only audit that makes no model call and exits
1 if any of the reviewer's own findings (inline thread or overflow) still lack
an answer. A thread is answered when someone with write access to the
repository resolved it or replied "fixed in <commit>", "disputed: <reason>" or
"tracked in #<issue>"; an overflow finding needs the same words in a PR comment.
Bots' replies count only if named in ``--trusted-bots``. A gh/GraphQL outage
during the audit, or a permission that can't be read, fails the gate closed
(exit 1) rather than being mistaken for "everything answered".

Files the size limits left out or cut short are named in the log, in a posted
review and, under GitHub Actions, in an annotation and the job summary.

``--run-record PATH`` writes a small JSON summary of the run to PATH.  Under
GitHub Actions the run also writes the action outputs and a job summary
(:mod:`answerable.report`).  :func:`answerable.gate.decide_exit` decides the
exit code for every mode.
"""

from __future__ import annotations

import argparse
import asyncio
import html
import json
import logging
import os
import sys
import tomllib
from collections.abc import Callable, Mapping, MutableMapping
from dataclasses import replace
from pathlib import Path
from typing import Any, NoReturn, cast

from answerable import __version__, commands, events, local
from answerable import settings as settings_mod
from answerable.caps import SessionCapError
from answerable.carry import CARRY_EVENTS, CarriedForward
from answerable.config import (
    ConfigLoad,
    changed_trusted_files,
    diff_paths,
    load_default_branch_config,
    toml_error_line,
)
from answerable.contextdirs import ContextPathError, resolve_context_dirs
from answerable.credentials import find_exposed_credentials
from answerable.exports import EXPORT_SETTINGS, ExportPathError, ExportTargets, export_targets
from answerable.gate import ExitDecision, ExitInputs, Mode, Result, decide_exit
from answerable.gitattributes import MAX_GITATTRIBUTES_BYTES, GitAttributes
from answerable.github import CodeHost, CommitRecord, GitHubClient, GitHubError, PRMeta
from answerable.holds import REASONS as HOLD_REASONS
from answerable.instructions import (
    ReviewContext,
    TrustedFileError,
    fetch_context_files,
    files_wanted,
)
from answerable.ledger import ExportMeta, FindingsLedger, findings_document
from answerable.markers import _ALL_COMMENT_TERMINAL_MARKERS
from answerable.noise import CAPPED_REASON, SUPPRESS_REASONS, NoisePolicy
from answerable.noise import REASON_TEXT as NOISE_REASON_TEXT
from answerable.onerror import allowed_error
from answerable.output import OutputPolicy
from answerable.pinning import is_commit_sha
from answerable.policy import _INLINE_ANSWER_HELP as _INLINE_ANSWER_HELP
from answerable.policy import GatePolicy
from answerable.provider import base_url_host
from answerable.report import ReportItem, RunReport, md_code
from answerable.review import (
    _OVERFLOW_ACK_SENTINEL,
    ACK_FIX_HELD_BACK,
    ACK_IN_REVIEW,
    ACK_NO_WRITE,
    ACK_NOT_FIRST,
    ACK_PASTED_FINDING,
    ACK_SHOWN_HANDLE,
    ACK_WITHOUT_MARKER,
    ACK_WITHOUT_VERDICT,
    OverflowFinding,
    PostReviewResult,
    PRReviewer,
    ReviewThread,
    UnrepliedComments,
    WithheldFinding,
    _extract_thread_title,
)
from answerable.sanitize import (
    SafeLogFormatter,
    escape_annotation,
    safe_json,
    safe_lines,
    safe_log,
    scrub_secrets,
)
from answerable.sarif import sarif_document, unlocated_findings
from answerable.scope import OMIT_REASONS, REASON_TEXT, Coverage
from answerable.sessions import setup_problems
from answerable.settings import Settings
from answerable.shard import Unreviewed, unreviewed_note
from answerable.skip import decide_skip, skip_rules_set
from answerable.transcripts import TranscriptLog
from answerable.trust import Tampering

# What the reply-coverage gate says about an overflow finding it still counts
# as unanswered.  One line each and ASCII only: the help is also printed to
# stdout as a GitHub Actions annotation, which cannot span lines, and stdout is
# not UTF-8 on every runner.
_OVERFLOW_ANSWER_HELP = (
    "To answer an overflow finding, someone with write access adds a PR comment "
    f"(a conversation comment, not a review) containing {_OVERFLOW_ACK_SENTINEL} and a line with the "
    "finding's of-<hash> handle and a verdict: fixed in <commit>, fixed by #<PR>, "
    "disputed: <reason>, tracked in #<issue>, or one of these verdict phrases: "
    + " | ".join(_ALL_COMMENT_TERMINAL_MARKERS)
    + " Example line: of-1a2b3c4d - Fixed in abc1234. One finding "
    "per line: only the first handle on a line is counted. Then re-run this check."
)
_OVERFLOW_ACK_NOTES = {
    ACK_NO_WRITE: (
        "an acknowledgement comment answers this handle, but its author doesn't "
        "have write access to this repository, or is a bot not listed in "
        "trusted-bots, so it was not counted"
    ),
    ACK_PASTED_FINDING: (
        "an acknowledgement comment lists this handle on a line copied from the "
        "review, which reads as the finding itself, so nothing on that line "
        "counts as an answer; give the handle and its verdict a line of their own"
    ),
    ACK_FIX_HELD_BACK: (
        "an acknowledgement comment gives this handle a fix in plain words, but "
        "a word after the fix (a question mark, or a word such as once, will, "
        "pending, didn't, partially or reverted) makes it read as unfinished, so "
        "it was not counted; if the fix has landed, leave that word out or move "
        "the explanation to a line of its own"
    ),
    ACK_WITHOUT_VERDICT: (
        "an acknowledgement comment lists this handle, but on a line with no "
        "verdict (no fix, dispute with a reason, issue or verdict phrase), or in "
        "a quote or a code block, so it was not counted"
    ),
    ACK_NOT_FIRST: (
        "an acknowledgement comment lists this handle after another one on the "
        "same line; only the first handle on a line is counted, so give it a "
        "line of its own"
    ),
    ACK_IN_REVIEW: (
        "an acknowledgement for this handle was submitted as a review; only PR "
        "conversation comments are read, so it was not counted"
    ),
    ACK_WITHOUT_MARKER: (
        "a PR comment gives this handle a verdict, but the comment lacks the "
        f"{_OVERFLOW_ACK_SENTINEL} marker, so it was not read as an acknowledgement"
    ),
    ACK_SHOWN_HANDLE: (
        "this finding's line is in a review body Answerable did not write, or one "
        "someone else edited, and the handle the line shows does not count for it; "
        "list this handle instead"
    ),
}

# What the gate says about a thread it counts as unanswered, after the reason:
# :data:`answerable.policy._INLINE_ANSWER_HELP`, whose ``{resolve}`` slot
# :meth:`GatePolicy.inline_answer_help` fills from the ``resolvers`` setting.

# GitHub shows about ten error annotations per step and drops the rest.
_MAX_ANNOTATIONS = 10

# ---------------------------------------------------------------------------
# Config defaults — optionally loaded from a TOML [review] section and/or
# ANSWERABLE_* environment variables. CLI arguments always win.  The full
# table is answerable.settings.SPECS; these are the eight keys read since 0.1.
# ---------------------------------------------------------------------------

_DEFAULT_MAX_DIFF_CHARS = 80_000
_DEFAULT_MAX_FILES = 50
# Diff shards reviewed separately (1 = off: truncate to one diff, as before).
_DEFAULT_MAX_SHARDS = 1
_DEFAULT_GH_TIMEOUT = 30
# Reply-coverage gate default (0 = off). Stored as 0/1 alongside the int
# options; coerced to bool at the argparse default below.
_DEFAULT_REQUIRE_COMMENT_REPLIES = 0
# Adversarial verification default (1 = on). Stored as 0/1 like the gate.
_DEFAULT_VERIFY_FINDINGS = 1
# Dedupe-against-existing-feedback default (1 = on).
_DEFAULT_DEDUPE_FINDINGS = 1
# Resolve-threads-whose-defect-is-fixed default (1 = on).
_DEFAULT_RESOLVE_FIXED_THREADS = 1

_CONFIG_KEYS: dict[str, int] = {
    "max_diff_chars": _DEFAULT_MAX_DIFF_CHARS,
    "max_files": _DEFAULT_MAX_FILES,
    "max_shards": _DEFAULT_MAX_SHARDS,
    "gh_timeout": _DEFAULT_GH_TIMEOUT,
    "require_comment_replies": _DEFAULT_REQUIRE_COMMENT_REPLIES,
    "verify_findings": _DEFAULT_VERIFY_FINDINGS,
    "dedupe_findings": _DEFAULT_DEDUPE_FINDINGS,
    "resolve_fixed_threads": _DEFAULT_RESOLVE_FIXED_THREADS,
}

# Environment variable naming an explicit config file (searched first).
CONFIG_ENV_VAR = "ANSWERABLE_CONFIG"
# Set to 1 by action.yml, where the working directory is the PR's checkout:
# ./answerable.toml is then skipped, since the PR's author could write it.
IGNORE_REPO_CONFIG_ENV_VAR = "ANSWERABLE_IGNORE_REPO_CONFIG"
# Per-key environment overrides: ANSWERABLE_MAX_DIFF_CHARS, etc.
_ENV_PREFIX = "ANSWERABLE_"


def _config_candidates() -> list[Path]:
    """Config files searched in order; the first with a non-empty [review] wins."""
    candidates: list[Path] = []
    explicit = os.environ.get(CONFIG_ENV_VAR)
    if explicit:
        candidates.append(Path(explicit))
    if not _ignore_repo_config():
        candidates.append(Path.cwd() / "answerable.toml")
    return candidates


def _ignore_repo_config() -> bool:
    return os.environ.get(IGNORE_REPO_CONFIG_ENV_VAR) == "1"


def _in_checkout(path: Path) -> bool:
    """Whether *path* is a file the pull request could have written.

    Under GitHub Actions the working directory is normally the PR's checkout,
    so a config file whose real path is inside it is the PR's.
    """
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return False
    try:
        real = Path(os.path.realpath(path))
        return real.is_relative_to(Path(os.path.realpath(Path.cwd())))
    except (OSError, ValueError):
        return True


def _ascii(message: str) -> str:
    """*message* in ASCII, for an annotation: stdout is not UTF-8 on every runner."""
    return message.encode("ascii", "backslashreplace").decode("ascii")


def _annotate(level: str, message: str) -> None:
    """Print *message* as a GitHub Actions annotation; do nothing elsewhere.

    *message* may quote the pull request, so it is encoded as a workflow
    command's data must be, or a line break in it could start another command.
    ASCII only, because stdout is not UTF-8 on every runner.  Unlike
    :meth:`RunReport.annotate` it adds nothing to the job summary and may be
    called more than once per kind of message.
    """
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    print(f"::{level} title=Answerable::{escape_annotation(_ascii(message))}", flush=True)


def _one_line(text: str, limit: int) -> str:
    """Return *text*, which the pull request may have chosen, safe for a log line.

    One line of at most *limit* printable characters, without the ``##[`` that
    the Actions runner reads as a workflow command anywhere in a line.
    """
    text = " ".join(text.split()).replace("##[", "##?")
    return "".join(c if c.isprintable() else "?" for c in text)[:limit]


def _report_unanswered(
    unreplied: UnrepliedComments, log: logging.Logger, gate: GatePolicy, *, room: int = _MAX_ANNOTATIONS,
) -> None:
    """Say, for each unanswered finding, why, and which words would answer it.

    Each gets a log line and, while there is *room* (GitHub shows about ten
    error annotations per step), an annotation; one more annotation counts
    the rest.  The words follow the ``resolvers`` setting
    (:meth:`GatePolicy.inline_answer_help`).
    """
    messages: list[str] = []
    for thread in unreplied.inline:
        title = _one_line(_extract_thread_title(thread.body or "") or "(untitled)", 120)
        where = _one_line(f"{thread.path}:{thread.line}" if thread.line else str(thread.path), 200)
        why = unreplied.inline_notes.get(thread.thread_id, "")
        how = gate.inline_answer_help(resolved=thread.is_resolved)
        messages.append(f'Unanswered: {where} "{title}". {why} {how}')
    for finding in unreplied.overflow:
        handle = _answer_handle(finding)
        title = _one_line(finding.title, 120)
        where = _one_line(f"{finding.file}:{finding.line}", 200)
        note = _OVERFLOW_ACK_NOTES.get(
            unreplied.overflow_notes.get(handle, ""),
            "No PR comment acknowledges this handle",
        )
        messages.append(f'Unanswered: {_one_line(handle, 40)} {where} "{title}": {note}.')
    for message in messages:
        log.error("%s", message)

    shown = messages if len(messages) <= room else messages[: max(room - 1, 0)]
    for message in shown:
        _annotate("error", message)
    if len(messages) > len(shown):
        _annotate("error", f"{len(messages) - len(shown)} more unanswered finding(s): see the log.")


def _report_unreviewed(unreviewed: object, log: logging.Logger, report: RunReport) -> bool:
    """Name the files the size limits kept from a full review; return whether
    there were any.

    A run that finds nothing posts nothing, so this is the only sign that such
    a pull request wasn't read in full: a log line naming every file, and an
    annotation and a job summary line naming the first few.
    """
    if not isinstance(unreviewed, Unreviewed):
        return False
    note = unreviewed_note(unreviewed)
    if not note:
        return False
    log.warning("%s", unreviewed_note(unreviewed, cap=None))
    report.annotate("warning", "unreviewed", _ascii(note), note=f"**Answerable:** {note}")
    return True


def _log_ignored_files(log: logging.Logger, report: RunReport) -> None:
    """Say which files in the checkout look like reviewer setup but aren't used."""
    cwd = Path.cwd()
    if (
        _ignore_repo_config()
        and not os.environ.get(CONFIG_ENV_VAR)
        and report.config.source != "default-branch"
        and (cwd / "answerable.toml").is_file()
    ):
        message = (
            "answerable.toml in the checkout is ignored, because the pull request "
            "can change it. Use the action's inputs, or leave its config input "
            "unset to read answerable.toml from the default branch."
        )
        log.warning("%s", message)
        report.annotate("warning", "checkout-config", message)
    if any((cwd / name).is_file() for name in ("CLAUDE.md", ".claude/CLAUDE.md")):
        log.info("CLAUDE.md is not loaded as instructions; the reviewer can only read it as a file")


# The warning naming legacy keys read in a form only earlier versions took.
_DEPRECATED_SETTINGS = "Some settings use a deprecated form, read as earlier versions read them: "


def _load_toml_defaults(load: ConfigLoad | None = None) -> dict[str, Any]:
    """Load the [review] section from the first local config file that has one.

    Only the settings present in the file are returned.  A file that does not
    parse is skipped, as before, and so, with a warning, is an
    ``ANSWERABLE_CONFIG`` path that is not a file; with *load*, the file that
    does not parse and every setting left out
    (unknown, wrong type, not allowed from a file, or, for a file inside the
    checkout under GitHub Actions, anything but the eight legacy keys) are
    listed in ``load.ignored``.
    """
    ignored = load.ignored if load is not None else None
    deprecated = load.deprecated if load is not None else None
    explicit = os.environ.get(CONFIG_ENV_VAR)
    for candidate in _config_candidates():
        if not candidate.is_file():
            if explicit and candidate == Path(explicit):
                logging.getLogger("answerable.cli").warning(
                    "%s names %s, which is not a file; it is not read",
                    CONFIG_ENV_VAR, safe_log(str(candidate)),
                )
            continue
        try:
            data = tomllib.loads(candidate.read_text(encoding="utf-8"))
        except Exception as exc:
            if ignored is not None:
                line = toml_error_line(exc) if isinstance(exc, tomllib.TOMLDecodeError) else None
                where = f", line {line}" if line else ""
                ignored.append(f"{safe_log(candidate.name)} (does not parse{where})")
            continue
        section = data.get("review", {})
        if isinstance(section, dict) and section:
            values = settings_mod.values_from_file(
                section, restricted=_in_checkout(candidate), ignored=ignored, deprecated=deprecated,
            )
            if load is not None:
                load.source, load.path, load.found = "local", str(candidate), True
            logging.getLogger("answerable.cli").info(
                "Settings file: %s, %d setting(s)", safe_log(str(candidate)), len(values),
            )
            return values
    return {}


def _load_env_overrides(load: ConfigLoad | None = None) -> dict[str, Any]:
    """Read ANSWERABLE_<NAME> overrides from the environment (present ones only)."""
    return settings_mod.values_from_env(
        os.environ,
        ignored=load.ignored if load is not None else None,
        deprecated=load.deprecated if load is not None else None,
    )


def _load_review_defaults(load: ConfigLoad | None = None) -> dict[str, Any]:
    """Merge local config-file defaults with environment overrides (env wins)."""
    result = _load_toml_defaults(load)
    result.update(_load_env_overrides(load))
    return result


def _config_host(repo: str, timeout: int, host: str | None = None) -> GitHubClient:
    """The client that reads the settings file from the default branch."""
    return GitHubClient(repo, timeout=timeout, host=host)


def _pr_host(repo: str, timeout: int, host: str | None = None) -> GitHubClient:
    """The client that reads the pull request for the skip rules."""
    return GitHubClient(repo, timeout=timeout, host=host)


def _session_root() -> Path:
    """The directory Claude sessions run in and may read: the working directory."""
    return Path.cwd()


# What a pass that stopped at a session cap kept, for the incomplete warning.
_INCOMPLETE_EFFECTS = {
    "verification": "findings were posted unverified",
    "dedupe": "findings were not checked against earlier feedback",
    "fix check": "no thread was resolved",
}
# The one pass the review marks incomplete for another reason, and what it kept.
# It fails the review whatever fail-on-incomplete says (_exit_inputs).
_DISPUTES_LEFT_OUT = "dispute check"
# What it kept and what clears it, when the result names no thread
# (_dispute_check_text says which threads, and why, when it does).
_DISPUTES_LEFT_OUT_EFFECT = (
    "the fix check's context budget left disputes unchecked, or the fix check reached a "
    "session cap before judging them, while someone was past the 50-person permission "
    "budget, so they still answer their threads"
)
_DISPUTES_LEFT_OUT_REMEDY = (
    "To clear it, have someone who can answer resolve each disputed thread, or answer there "
    "with something other than a dispute, such as \"Fixed in <commit>\"; resolve open threads "
    "that need no more work, so that fewer are checked before them; or raise the session cap "
    "the fix check reached"
)
# How many threads a dispute-check message names.
_UNJUDGED_NAMED = 10


# The flags of v0.2.0.  argparse takes any prefix only one flag starts with,
# so a prefix v0.2.0 took could become ambiguous when a newer flag shares it
# (``--max-f``: ``--max-files`` and ``--max-findings``); :class:`_Parser`
# keeps it naming the v0.2.0 flag.
_V020_FLAGS = frozenset({
    "--repo", "--pr", "--max-diff-chars", "--max-files", "--max-shards", "--gh-timeout",
    "--dry-run", "--require-comment-replies", "--skip-verification", "--skip-dedupe",
    "--skip-resolve-fixed", "--run-record",
})


class _Parser(argparse.ArgumentParser):
    """An argument parser that reads a shortened v0.2.0 flag as v0.2.0 did."""

    def _get_option_tuples(
        self, option_string: str,
    ) -> list[tuple[argparse.Action, str, str | None]]:
        # The flags that *option_string* may shorten.  Each tuple starts
        # (action, option string, ...) on every supported Python.
        tuples = super()._get_option_tuples(option_string)
        legacy = [t for t in tuples if t[1] in _V020_FLAGS]
        return legacy if len(tuples) > 1 and len(legacy) == 1 else tuples


def _build_parser() -> argparse.ArgumentParser:
    parser = _Parser(description="AI code review for PRs")
    parser.add_argument("--repo", help="GitHub repo (owner/repo); required")
    parser.add_argument(
        "--pr", type=int,
        help=(
            "PR number; required, except with --mode command (read from the event) "
            "and on a merge_group event (read from the merge queue branch)"
        ),
    )
    parser.add_argument(
        "--mode", choices=("review", "replies", "command"),
        help=(
            "'review' reviews the diff and posts findings; 'replies' only checks "
            "that every reviewer finding has a reply; 'command' runs the "
            "/answerable comment command in the issue_comment event. Given, it "
            "wins over require_comment_replies from files and the environment"
        ),
    )
    parser.add_argument(
        "--local", action="store_true",
        help=(
            "Review the local git repository's diff instead of a pull request: "
            "nothing is read from or posted to GitHub"
        ),
    )
    parser.add_argument(
        "--base", metavar="REF",
        help=(
            "With --local: review the changes since the merge base of REF and HEAD "
            "(default: origin/HEAD, origin/main, origin/master, main or master)"
        ),
    )
    parser.add_argument(
        "--uncommitted", action="store_true",
        help=(
            "With --local: review the working tree, untracked files included, "
            "against HEAD (or against the merge base, with --base)"
        ),
    )
    parser.add_argument(
        "--json", action="store_true",
        help="With --local: print the findings as JSON on stdout instead of text",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print review to stdout instead of posting",
    )
    parser.add_argument(
        "--run-record", metavar="PATH",
        help=(
            "Write a JSON summary of the run (outcome, session and tool "
            "counts, cost; no code or finding text) to PATH"
        ),
    )
    # Set by the action when no Anthropic credential was given, so a skip
    # rule can still pass the run; without a skip the run fails before any
    # session (:func:`_check_session_setup`).
    parser.add_argument(
        "--missing-anthropic-credential", action="store_true", help=argparse.SUPPRESS,
    )
    settings_mod.add_arguments(parser)
    return parser


def _record_mode(mode: str, dry_run: bool) -> Mode:
    """The run's mode as the run record and :func:`decide_exit` name it."""
    if mode in ("replies", "command", "local"):
        return _as_mode(mode)
    return "dry-run" if dry_run else "review"


def _exit(report: RunReport, decision: ExitDecision, *, always: bool) -> None:
    """Record *decision*; exit with its code if it fails or *always*.

    A review that passes returns from :func:`main` instead, as it always has.
    """
    report.result = decision.result
    if decision.code or always:
        sys.exit(decision.code)


def _record_partly_posted(report: RunReport, partial: object) -> None:
    """Record what a review that failed while posting had done before it stopped.

    *partial* is :attr:`PRReviewer.partly_posted`: the findings in the bodies
    already posted, the bugs whose threads were already reopened, and the
    findings already escalated to an issue, with those it had already
    decided not to post.  Those are ``posted``, ``reopened``, ``escalated``,
    ``tracked``, ``existing-thread`` and ``capped`` in the findings file;
    the posted and reopened are counted in the run record's ``posted``, and
    the escalated in the job summary.  The rest stay ``unposted``.
    """
    if not isinstance(partial, PostReviewResult):
        return
    if report.ledger is not None:
        report.ledger.settle(**{
            "posted": partial.posted, "reopened": partial.reopened,
            "escalated": partial.disputed, "tracked": partial.filtered,
            "existing-thread": partial.skipped, "capped": partial.capped,
        })
    if partial.disputed:
        report.count("Escalated to an issue", len(partial.disputed))
    actioned = partial.posted + partial.reopened
    if not actioned:
        return
    report.posted = len(actioned)
    report.posted_items = [ReportItem.of_finding(f) for f in actioned]


def _fail(report: RunReport, error: str, *, allowed: bool = False) -> NoReturn:
    """End the run as failed by *error* (an exception class name).

    With *allowed* (:func:`_allow_error`) a review passes with result
    ``error-allowed`` instead.
    """
    report.failure_reason = error
    _exit(report, decide_exit(ExitInputs(
        mode=_as_mode(report.mode), error=error, error_allowed=allowed,
    )), always=True)
    raise AssertionError("unreachable")  # pragma: no cover


# What each error on-error: warn allows was, for the log and the annotation.
_ALLOWED_ERROR_LOG = {
    "anthropic": "Claude could not be reached for want of a working credential, credit or quota",
    "github": "GitHub failed or could not be reached while the pull request was read",
    "credential": "no Anthropic credential was given",
}


def _allow_error(
    settings: Settings | None, report: RunReport, log: logging.Logger, kind: str | None,
) -> bool:
    """Whether ``on-error: warn`` lets the run pass with an error of *kind*.

    Only a review (never a dry run, the replies check or a merge queue run),
    and only *kind*s :func:`answerable.onerror.allowed_error` or the missing
    credential give.  When it does, a warning says the review did not run.
    """
    if kind not in _ALLOWED_ERROR_LOG or report.mode != "review":
        return False
    if GatePolicy.from_settings(settings).on_error != "warn":
        return False
    if os.environ.get("GITHUB_EVENT_NAME") == "merge_group":
        return False
    message = (
        f"Review did not run: {_ALLOWED_ERROR_LOG[kind]}. on-error is warn, so the "
        "check passes; fix the cause and run it again."
    )
    log.warning("%s", message)
    report.error_allowed = kind
    report.annotate("warning", "error-allowed", message)
    return True


_MODES: dict[str, Mode] = {
    "replies": "replies", "dry-run": "dry-run", "command": "command", "local": "local",
}


def _as_mode(mode: str) -> Mode:
    return _MODES.get(mode, "review")


def _resolve_settings(
    args: argparse.Namespace,
    cli_values: Mapping[str, Any],
    log: logging.Logger,
    report: RunReport,
) -> Settings:
    """Build the run's settings: CLI > env > settings file > defaults.

    With ``--config-source default-branch`` (the action's default) and no
    ``ANSWERABLE_CONFIG``, the settings file is read from the default branch;
    a failure to read it, other than its absence, ends the run (exit 1).
    With ``--mode`` given, ``require_comment_replies`` from the file and the
    environment is dropped.
    """
    load = report.config
    boot = settings_mod.resolve([("env", _load_env_overrides()), ("cli", cli_values)])
    report.job_summary = boot.get_bool("job_summary")
    source = boot.get_str("config_source")
    path = boot.get_str("config_path")
    layers: list[tuple[str, Mapping[str, Any]]]
    if os.environ.get(CONFIG_ENV_VAR):
        if source == "default-branch":
            log.info(
                "Settings file from %s; %s is not read from the default branch",
                CONFIG_ENV_VAR, path,
            )
        layers = [("config", _load_review_defaults(load))]
    elif source == "default-branch":
        report.trusted_paths.append(path)
        try:
            file_layer = load_default_branch_config(
                _config_host(
                    args.repo, boot.get_int("gh_timeout"), boot.get_str("github_host") or None,
                ),
                path, load,
            )
        except GitHubError as exc:
            hint = ""
            if exc.status in (401, 403) or "Resource not accessible" in str(exc):
                hint = (
                    " The token needs contents: read, or set the action's config "
                    "input to off."
                )
            log.error(
                "Could not read %s from the default branch: %s%s",
                path, safe_log(str(exc)), hint,
            )
            report.annotate(
                "error", "config",
                f"Could not read {path} from the default branch, so the run stops "
                f"rather than use other settings.{hint} See the log.",
                note=f"Could not read {md_code(path)} from the default branch, so the run stopped.",
            )
            _fail(report, type(exc).__name__)
        layers = [("file", file_layer), ("env", _load_env_overrides(load))]
        if load.parse_error:
            message = (
                f"{path} on the default branch does not parse ({load.parse_error}), "
                "so this run uses no settings file. Fix it on the default branch."
            )
            log.error("%s", message)
            report.annotate(
                "error", "config-parse", message,
                note=(
                    f"{md_code(path)} on the default branch does not parse "
                    f"({md_code(load.parse_error, 40)}), so this run used no settings file."
                ),
            )
    else:
        layers = [("config", _load_review_defaults(load))]
    if args.mode is not None:
        layers = [
            (name, {k: v for k, v in layer.items() if k != "require_comment_replies"})
            for name, layer in layers
        ]
    if load.ignored:
        message = "Some settings were ignored: " + ", ".join(load.ignored)
        log.warning("%s", message)
        report.annotate("warning", "settings", message)
    if load.deprecated:
        message = _DEPRECATED_SETTINGS + ", ".join(load.deprecated)
        log.warning("%s", message)
        report.annotate("warning", "settings-deprecated", message)
    return settings_mod.resolve([*layers, ("cli", cli_values)])


def main() -> None:
    parser = _build_parser()
    args = parser.parse_args()
    for flag, given in (("--base", args.base is not None), ("--uncommitted", args.uncommitted),
                        ("--json", args.json)):
        if given and not args.local:
            parser.error(f"{flag} needs --local")
    if args.local:
        _main_local(parser, args)
        return
    if not args.repo:
        parser.error("--repo is required")
    event = events.event_name()
    if args.pr is None and args.mode != "command" and event != "merge_group":
        parser.error("--pr is required")
    cli_values, problems = settings_mod.values_from_args(args)
    if problems:
        parser.error("; ".join(problems))
    wants_replies = cli_values.get("require_comment_replies")
    if args.mode == "review" and wants_replies is True:
        parser.error("--require-comment-replies conflicts with --mode review")
    if args.mode == "replies" and wants_replies is False:
        parser.error("--no-require-comment-replies conflicts with --mode replies")
    if args.mode == "command" and (wants_replies is not None or args.dry_run):
        parser.error("--mode command takes neither --dry-run nor --require-comment-replies")

    _configure_logging()
    log = logging.getLogger("answerable.cli")
    report = RunReport(
        repo=args.repo, pr=args.pr, version=__version__,
        mode=_record_mode(args.mode or ("replies" if wants_replies else "review"), args.dry_run),
        run_record_path=args.run_record,
    )
    report.event = event
    if event == "merge_group":
        report.mode = "replies"

    code: object = None
    try:
        if event == "merge_group":
            args.pr = _merge_group_pr(args, log, report)
        settings = _resolve_settings(args, cli_values, log, report)
        _forget_secrets()
        mode = args.mode or ("replies" if settings.get_bool("require_comment_replies") else "review")
        if event == "merge_group" and mode != "replies":
            # A merge queue run reads the replies gate whatever the mode: it
            # starts no session and needs no Claude credential.
            log.info("merge_group event: checking the replies of PR #%d", args.pr)
            mode = "replies"
        report.mode = _record_mode(mode, args.dry_run)
        report.job_summary = settings.get_bool("job_summary")
        report.provider = settings.get_str("provider")
        if mode in ("command", "replies"):
            _ignore_exports(settings, mode, log)
        if mode == "command":
            _run_command(args, settings, log, report)
            return
        _log_ignored_files(log, report)
        gitattributes: GitAttributes | None = None
        context: ReviewContext | None = None
        if mode != "replies":
            # A skip starts no session, so it is decided before the checks.
            if _skip_review(args, settings, log, report):
                return
            # Both before any Claude session; the replies audit starts none.
            _check_session_setup(
                settings, log, report,
                missing_credential=getattr(args, "missing_anthropic_credential", False) is True,
            )
            dirs = _resolve_context_dirs(args, settings, log, report)
            _check_credentials(settings, log, report, dirs)
            _check_exports(settings, log, report, dirs, run_record=args.run_record)
            gitattributes = _load_gitattributes(args, settings, log, report)
            context = _load_review_context(args, settings, log, report, dirs)

        reviewer = PRReviewer(
            github_repo=args.repo,
            max_diff_chars=settings.get_int("max_diff_chars"),
            max_files=settings.get_int("max_files"),
            max_shards=settings.get_int("max_shards"),
            gh_timeout=settings.get_int("gh_timeout"),
            verify_findings=settings.get_bool("verify_findings"),
            dedupe_findings=settings.get_bool("dedupe_findings"),
            resolve_fixed=settings.get_bool("resolve_fixed_threads"),
            trusted_bots=settings.get_str("trusted_bots"),
            settings=settings,
            checkout=_session_root(),
            gitattributes=gitattributes,
            context=context,
            transcripts=_transcript_log(report),
        )
        report.stats = reviewer.stats
        _run(args, reviewer, log, report, settings)
    except SystemExit as exc:
        code = exc.code
        raise
    except BaseException as exc:
        code = 1
        report.failure_reason = type(exc).__name__
        raise
    finally:
        report.finish(code)
        _write_exports(report, log)
        if args.run_record:
            report.write_run_record(args.run_record, log)
        report.write_outputs(log)
        report.write_job_summary(log)


def _configure_logging() -> None:
    """Log to stderr through :class:`SafeLogFormatter`, so no logged line is a
    workflow command or carries a token.  A no-op when logging is set up already."""
    handler = logging.StreamHandler()
    handler.setFormatter(SafeLogFormatter("%(levelname)s: %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler])


def _say(text: object) -> None:
    """Print *text* to the log: entities decoded for reading, each line made
    safe by :func:`safe_log`, and tokens scrubbed."""
    shown = html.unescape(text if isinstance(text, str) else str(text))
    print(safe_lines(scrub_secrets(shown)))


def _forget_secrets(environ: MutableMapping[str, str] | None = None) -> None:
    """Drop secret settings' variables (``marker_key``) from the environment.

    Called once the settings are read, so no Claude session or ``gh`` call
    inherits them.
    """
    env = os.environ if environ is None else environ
    for spec in settings_mod.SPECS:
        if spec.secret:
            env.pop(spec.env, None)
            if spec.input:
                env.pop("INPUT_" + spec.input.upper().replace("-", "_"), None)


# The action's error when review mode has no Anthropic credential.
_MISSING_CREDENTIAL = (
    "mode 'review' needs anthropic-api-key or claude-code-oauth-token (or, with "
    "anthropic-base-url, ANTHROPIC_AUTH_TOKEN in the step's env)"
)


def _check_session_setup(
    settings: Settings, log: logging.Logger, report: RunReport, *,
    missing_credential: bool = False,
) -> None:
    """End the run (exit 1) if the model or provider settings cannot start a session.

    *missing_credential* is the action saying it was given no Anthropic
    credential; it fails the run here, after the skip rules.
    """
    if missing_credential:
        log.error("%s", _MISSING_CREDENTIAL)
        report.annotate("error", "setup", _MISSING_CREDENTIAL)
        _fail(report, "setup", allowed=_allow_error(settings, report, log, "credential"))
    problems = setup_problems(settings)
    if problems:
        message = "Claude sessions cannot start: " + "; ".join(problems) + "."
        log.error("%s", message)
        report.annotate("error", "setup", message)
        _fail(report, "setup")
    gateway = base_url_host(settings)
    log.info(
        "Claude sessions: provider %s%s, model %s",
        settings.get_str("provider"),
        f" through the gateway at {gateway}" if gateway else "",
        safe_log(settings.get_str("model")) or "built-in",
    )


def _check_credentials(
    settings: Settings, log: logging.Logger, report: RunReport, dirs: list[Path] | None = None,
) -> None:
    """End the run (exit 1) if credentials are readable where sessions run:
    the working directory and the context directories *dirs*.

    ``allow_credentials_in_checkout`` turns the refusal into a warning.
    """
    exposures = find_exposed_credentials([_session_root(), *(dirs or [])])
    if not exposures:
        return
    listing = "; ".join(f"{safe_log(e.where)} ({e.what})" for e in exposures[:10])
    shown = ", ".join(md_code(e.where) for e in exposures[:10])
    if settings.get_bool("allow_credentials_in_checkout"):
        message = (
            f"Credentials are readable in the working directory, where the model can read them: "
            f"{listing}. allow-credentials-in-checkout is set, so the review runs anyway."
        )
        log.warning("%s", message)
        report.annotate(
            "warning", "credentials", message,
            note=f"Credentials readable by the model in {shown}; allow-credentials-in-checkout is set.",
        )
        return
    message = (
        f"Credentials are readable in the working directory, where the model could read them: "
        f"{listing}. Check out with persist-credentials: false, and keep credential files out of "
        "the working directory (or check the pull request out into a subdirectory). To run "
        "anyway, which is unsafe, set allow-credentials-in-checkout: true."
    )
    log.error("%s", message)
    report.annotate(
        "error", "credentials", message,
        note=f"The run stopped: credentials readable by the model in {shown}.",
    )
    _fail(report, "credentials_in_checkout")


_TRANSCRIPT_WARNING = (
    "debug-transcript-dir is set: each Claude session's prompts and messages, with the pull "
    "request's text and diff and every file the model read, are written there. Credentials "
    "are scrubbed, but do not upload the files as an artifact from a pull request run on a "
    "public repository."
)


def _ignore_exports(settings: Settings, mode: str, log: logging.Logger) -> None:
    """Say that a mode which starts no review writes none of the exports set."""
    given = [flag for name, flag in EXPORT_SETTINGS.items() if settings.get_str(name)]
    if given:
        log.info("%s ignored: mode %s starts no review", ", ".join(given), mode)


def _check_exports(
    settings: Settings, log: logging.Logger, report: RunReport, dirs: list[Path], *,
    run_record: str | None = None,
) -> ExportTargets:
    """End the run (exit 1) if an export path may not be written; the checked paths.

    Every path must lead outside the working directory, the context
    directories *dirs*, and every directory ``context_paths`` names, given to
    this run or not (:func:`answerable.exports.export_targets`).
    """
    root = _session_root()
    readable = [*dirs, *(Path(os.path.join(root, value)) for value in settings.get_list("context_paths"))]
    try:
        targets = export_targets(
            settings, cwd=root, readable=readable,
            reserved=[Path(os.path.abspath(run_record))] if run_record else [],
        )
    except ExportPathError as exc:
        message = f"{exc}. The run stops."
        log.error("%s", safe_log(message))
        report.annotate(
            "error", "exports", message,
            note="The run stopped: an export path cannot be used. See the log.",
        )
        _fail(report, "export_path")
    report.exports = targets
    if targets.transcript_dir is not None:
        log.warning("%s", _TRANSCRIPT_WARNING)
        report.annotate("warning", "transcripts", _TRANSCRIPT_WARNING)
    return targets


def _transcript_log(report: RunReport) -> TranscriptLog | None:
    """The run's session transcripts (``debug_transcript_dir``), or ``None``."""
    exports = report.exports
    if exports is None or exports.transcript_dir is None:
        return None
    report.transcripts = TranscriptLog(exports.transcript_dir)
    return report.transcripts


def _write_exports(report: RunReport, log: logging.Logger) -> None:
    """Write the findings file and the SARIF file the run asked for.

    Only after a review ran: a run that skipped, carried a verdict forward or
    stopped before the review's result writes neither.  A failure is logged
    and never changes the run's result.
    """
    if report.transcripts is not None and report.transcripts.files:
        report.count("Session transcripts written", len(report.transcripts.files))
    exports = report.exports
    if exports is None or not exports.wants_findings:
        return
    try:
        ledger = report.ledger
        if ledger is None:
            log.info("No findings file or SARIF file was written: no review result")
            return
        meta = ExportMeta(
            version=report.version, mode=report.mode, repo=report.repo, pr=report.pr,
            head_sha=report.reviewed_sha,
            result=str(report.result) if report.result is not None else None,
        )
        for name, document in (
            ("findings_file", findings_document if exports.findings_file is not None else None),
            ("sarif_file", sarif_document if exports.sarif_file is not None else None),
        ):
            if document is None:
                continue
            data = document(ledger, meta)
            text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
            written = exports.write(name, text, log=log)
            if written is not None:
                setattr(report, f"{name}_path", str(written))
                log.info("Wrote the %s: %s", EXPORT_SETTINGS[name], safe_log(str(written)))
                if name == "sarif_file" and (left_out := unlocated_findings(data)):
                    log.info(
                        "%d finding(s) on files that are not in the diff were left out of the SARIF file",
                        left_out,
                    )
                    report.count("Findings outside the diff left out of the SARIF file", left_out)
    except Exception as exc:
        log.warning("Could not write the exports: %s", type(exc).__name__)


def _resolve_context_dirs(
    args: argparse.Namespace, settings: Settings, log: logging.Logger, report: RunReport,
) -> list[Path]:
    """The checked context directories (``context_paths``) the sessions may also read.

    A path that may not be read ends the run (exit 1): the workflow asked for
    it, so a review without it, or with something else, is not what it asked
    for.  For a pull request from a fork, or one whose origin cannot be told,
    there are none unless ``context_paths_on_forks`` is set.
    """
    values = settings.get_list("context_paths")
    if not values:
        return []
    try:
        dirs = resolve_context_dirs(values, cwd=_session_root())
    except ContextPathError as exc:
        message = f"context-paths cannot be used: {exc}. The run stops."
        log.error("%s", safe_log(message))
        report.annotate(
            "error", "context-paths", message,
            note="The run stopped: a context path cannot be used. See the log.",
        )
        _fail(report, "context_paths")
    if settings.get_bool("context_paths_on_forks"):
        report.context_dirs = len(dirs)
        return dirs
    host = _pr_host(
        args.repo, settings.get_int("gh_timeout"), settings.get_str("github_host") or None,
    )
    try:
        meta = host.get_pr_meta(args.pr)
    except Exception as exc:
        log.warning("Could not read where the pull request comes from: %s", safe_log(str(exc)))
        meta = None
    fork = meta.is_cross_repository if isinstance(meta, PRMeta) else None
    if fork is not False:
        message = (
            "context-paths are not given to the review: the pull request comes from a fork, "
            "or that could not be told. Set context-paths-on-forks: true to give them anyway."
        )
        log.warning("%s", message)
        report.annotate("warning", "context-paths", message)
        return []
    report.context_dirs = len(dirs)
    return dirs


def _load_review_context(
    args: argparse.Namespace,
    settings: Settings,
    log: logging.Logger,
    report: RunReport,
    dirs: list[Path],
) -> ReviewContext:
    """The run's trusted instructions (:class:`~answerable.instructions.ReviewContext`).

    The instructions, learnings and agent guideline files are read through
    the API from the default branch, at the commit the settings file was read
    at (or the default branch's commit when no settings file was read from
    it).  With the settings from the default branch, the default file names
    are read; otherwise only files a setting names.  An instructions or
    learnings file that cannot be read ends the run (exit 1), except that one
    with the default name that is too large or not text is left out with a
    warning.
    """
    default_branch = report.config.source == "default-branch"
    files = None
    if files_wanted(settings, default_branch=default_branch):
        host = _config_host(
            args.repo, settings.get_int("gh_timeout"), settings.get_str("github_host") or None,
        )
        try:
            sha = report.config.sha if default_branch else None
            if not sha:
                sha = host.get_default_branch_sha().sha
            if not is_commit_sha(sha) or not isinstance(sha, str):
                raise GitHubError("the default branch's commit is unknown")
            files = fetch_context_files(host, sha, settings, default_branch=default_branch)
        except (GitHubError, TrustedFileError) as exc:
            if isinstance(exc, TrustedFileError):
                path, cause = exc.path, exc.cause
            else:
                path, cause = "the review instructions", exc
            log.error(
                "Could not read %s from the default branch: %s", safe_log(path), safe_log(str(cause)),
            )
            report.annotate(
                "error", "instructions",
                f"Could not read {path} from the default branch, so the run stops rather "
                "than review without the team's instructions. See the log. To review "
                "without the file, set instructions-file or learnings-file to off.",
                note=f"Could not read {md_code(path)} from the default branch, so the run stopped.",
            )
            _fail(report, "trusted_files")
        report.trusted_paths.extend(files.asked)
        if files.unused:
            message = (
                "Some instruction files on the default branch were not used, as they are "
                "over 20 KB or not text: " + ", ".join(files.unused) + ". To require a file, "
                "name it in instructions-file or learnings-file; off reads none."
            )
            log.warning("%s", message)
            report.annotate("warning", "instructions-unused", message)
        if files.skipped:
            message = "Some agent guideline files were not used: " + ", ".join(files.skipped)
            log.warning("%s", message)
            report.annotate("warning", "agent-guidelines", message)
    context = ReviewContext.from_settings(settings, files, [str(d) for d in dirs])
    report.instructions = context.sources()
    if context.has_section():
        log.info("Review instructions: %s", ", ".join(report.instructions))
    return context


def _skip_review(
    args: argparse.Namespace, settings: Settings, log: logging.Logger, report: RunReport,
) -> bool:
    """Whether a skip rule (:mod:`answerable.skip`) holds; if so, record it and end the run.

    The pull request is read only when a rule is set.  A failed read means
    no skip: the run goes on to review, and fails there if GitHub is down.
    A skip exits 0 (a dry run included) with result ``skipped``.
    """
    if not skip_rules_set(settings):
        return False
    host = _pr_host(
        args.repo, settings.get_int("gh_timeout"), settings.get_str("github_host") or None,
    )
    try:
        meta = host.get_pr_meta(args.pr)
    except Exception as exc:
        log.warning("Could not read the pull request for the skip rules, so it is reviewed: %s",
                    safe_log(str(exc)))
        return False

    def commits() -> list[CommitRecord] | None:
        try:
            return host.get_pr_commits(args.pr)
        except Exception as exc:
            log.warning("Could not read the pull request's commits for skip-authors, so it "
                        "is reviewed: %s", safe_log(str(exc)))
            return None

    skip = decide_skip(settings, meta, commits)
    if skip is None:
        return False
    log.warning("%s", skip.message)
    report.skipped_reason = skip.reason
    report.posted = 0
    report.blocking = 0
    report.annotate("warning", "skipped", skip.message)
    _exit(report, decide_exit(ExitInputs(mode=_as_mode(report.mode), skipped=True)), always=True)
    return True


def _load_gitattributes(
    args: argparse.Namespace, settings: Settings, log: logging.Logger, report: RunReport,
) -> GitAttributes | None:
    """The default branch's root ``.gitattributes``, for ``gitattributes_filter = "generated"``.

    Read through the API at the commit the settings file was read at, or the
    default branch's commit when no settings file was read from it.  A file
    that is absent gives no rules; one that cannot be read gives no rules
    and a warning, so every file is reviewed.
    """
    if settings.get_str("gitattributes_filter") != "generated":
        return None
    report.trusted_paths.append(".gitattributes")
    host = _config_host(
        args.repo, settings.get_int("gh_timeout"), settings.get_str("github_host") or None,
    )
    try:
        sha = report.config.sha if report.config.source == "default-branch" else None
        if not sha:
            sha = host.get_default_branch_sha().sha
        text = host.get_file_text(".gitattributes", sha, max_bytes=MAX_GITATTRIBUTES_BYTES)
    except GitHubError as exc:
        message = (
            "Could not read .gitattributes from the default branch, so "
            "gitattributes-filter leaves no file out. See the log."
        )
        log.warning("Could not read .gitattributes from the default branch: %s", safe_log(str(exc)))
        report.annotate("warning", "gitattributes", message)
        return None
    if text is None:
        log.info("No .gitattributes on the default branch; gitattributes-filter leaves no file out")
        return None
    return GitAttributes.parse(text)


def _note_coverage(
    result: Any, log: logging.Logger, report: RunReport, *, size_reported: bool = False,
) -> None:
    """Record what the review did not read, and warn when it is not the whole diff.

    Never fails the run.  One warning when ``include_paths`` left out more
    than half of the changed files, another when files were left out or cut
    short for size or for lack of a diff.  With *size_reported*
    (:func:`_report_unreviewed` named the files the size limits left out or
    cut short), that warning names only the other reasons, as the review
    body's line does (``review._unreviewed_body_note``), and there is none
    when no other reason is left; the record still counts every file.
    """
    coverage = getattr(result, "coverage", None)
    if not isinstance(coverage, Coverage):
        return
    reasons = coverage.by_reason()
    report.not_reviewed = reasons
    report.omitted_files = len(coverage.omitted) + coverage.unlisted
    report.excluded_files = len(coverage.excluded)
    report.truncated_files = len(coverage.truncated)
    report.coverage_complete = coverage.complete
    report.not_reviewed_items = [
        (reason, path) for path, reason in [*coverage.omitted, *coverage.excluded]
    ] + [("truncated", path) for path in coverage.truncated]
    dropped = coverage.count("include-paths")
    if dropped and dropped * 2 > coverage.files:
        message = (
            f"include-paths left out {dropped} of {coverage.files} changed files, so most "
            "of this pull request was not reviewed. Check that include-paths names the "
            "paths you mean."
        )
        log.warning("%s", message)
        report.annotate("warning", "include-paths", message)
    if coverage.complete:
        return
    limits = {"size", "max-files"}
    truncated = coverage.truncated
    if size_reported:
        reasons = {reason: n for reason, n in reasons.items() if reason not in limits}
        truncated = []
    parts = [f"{REASON_TEXT[reason]}: {n}" for reason, n in reasons.items() if reason in OMIT_REASONS]
    if truncated:
        parts.append(f"reviewed in part: {len(truncated)}")
    if not parts:
        return
    message = f"The review did not read every changed file in full ({', '.join(parts)})."
    if truncated or limits & reasons.keys():
        message += " Raise max-diff-chars or max-files, or set max-shards above 1, to review more."
    if {"no-patch", "file-name", "api-limit"} & reasons.keys():
        message += " GitHub gave no diff for some files, so they were not reviewed."
    if "no-diff" in reasons:
        message += " git gave no diff for some untracked files, so they were not reviewed."
    if "filter" in reasons:
        message += (
            " Some files are under a filter driver the repository's git configuration sets, "
            "which a local review does not run, so they were not reviewed."
        )
    log.warning("%s", message)
    report.annotate("warning", "coverage", message)


def _named_threads(entries: list[Any]) -> str:
    """``path:line (title)`` of each of *entries*, at most :data:`_UNJUDGED_NAMED`."""
    named = [f"{u.where} ({u.title})" for u in entries[:_UNJUDGED_NAMED]]
    if len(entries) > _UNJUDGED_NAMED:
        named.append(f"{len(entries) - _UNJUDGED_NAMED} more")
    return ", ".join(named[:-1]) + (" and " if len(named) > 1 else "") + named[-1]


def _dispute_check_text(result: Any) -> tuple[str, str]:
    """What a ``dispute check`` kept, and what clears it: the threads the
    fix check left a dispute unjudged on, by cause
    (:class:`~answerable.review.UnjudgedDispute`), or, when *result* names
    none, both causes it may have had."""
    raw = getattr(result, "unjudged_disputes", None)
    entries = [
        u for u in (raw if isinstance(raw, list) else [])
        if all(isinstance(getattr(u, name, None), str) for name in ("where", "title", "cause"))
    ]
    if not entries:
        return _DISPUTES_LEFT_OUT_EFFECT, _DISPUTES_LEFT_OUT_REMEDY + "."
    context = [u for u in entries if u.cause == "context"]
    capped = [u for u in entries if u.cause != "context"]
    caps = " or ".join(dict.fromkeys(u.cause for u in capped))
    effects: list[str] = []
    remedies: list[str] = []
    if context:
        effects.append(
            "the fix check's 60,000-character context budget left out the disputes on "
            + _named_threads(context)
        )
        remedies.append(
            ("for the disputes left out, " if capped else "")
            + "have someone who can answer resolve each of those threads, or answer there "
            "with something other than a dispute, such as \"Fixed in <commit>\"; or resolve "
            "open threads that need no more work, so that fewer are checked before them"
        )
    if capped:
        effects.append(
            f"the fix check stopped at the {caps} cap before checking the disputes on "
            + _named_threads(capped)
        )
        remedies.append(
            ("for the disputes the cap stopped, " if context else "")
            + f"raise {caps}, or set it to 0 for no limit"
        )
    effect = (
        "; and ".join(effects)
        + ", while someone was past the 50-person permission budget, so they still answer "
        "their threads"
    )
    return effect, "To clear it, " + ". And ".join(remedies) + "."


def _note_incomplete(result: Any, log: logging.Logger, report: RunReport) -> None:
    """Warn once about passes that stopped at a session cap, and about
    disputes the fix check left unchecked past the permission budget: on
    which threads, why, and what clears it (:func:`_dispute_check_text`)."""
    raw = getattr(result, "incomplete", None)
    passes = [name for name in raw if isinstance(name, str)] if isinstance(raw, list) else []
    if not passes:
        return
    report.incomplete = passes
    capped = [name for name in passes if name != _DISPUTES_LEFT_OUT]
    parts = []
    if capped:
        effects = "; ".join(
            f"{name}: {_INCOMPLETE_EFFECTS.get(name, 'stopped early')}" for name in capped
        )
        parts.append(
            "some passes stopped at a session cap "
            f"(max-turns, max-cost-usd or session-timeout-minutes). {effects}."
        )
    if _DISPUTES_LEFT_OUT in passes:
        effect, remedy = _dispute_check_text(result)
        parts.append(f"{_DISPUTES_LEFT_OUT}: {effect}. {remedy}")
    message = "The review is incomplete: " + " ".join(parts)
    log.warning("%s", message)
    report.annotate("warning", "incomplete", message)


def _fail_cap(exc: SessionCapError, log: logging.Logger, report: RunReport) -> NoReturn:
    """End the run after the review itself stopped at a session cap."""
    message = (
        f"The review stopped at the {exc.setting} cap, so the pull request was not "
        f"reviewed. Raise {exc.setting}, or set it to 0 for no limit."
    )
    log.error("%s", message)
    report.annotate("error", "cap", message)
    _fail(report, "cap")


def _run(
    args: argparse.Namespace,
    reviewer: PRReviewer,
    log: logging.Logger,
    report: RunReport,
    settings: Settings | None = None,
) -> None:
    """Run the selected mode, exiting 1 on failure and noting why in *report*."""
    if settings is None:
        settings = reviewer.settings if isinstance(reviewer.settings, Settings) else Settings()
    if report.mode == "replies":
        _run_replies(args, reviewer, log, report, settings)
        return

    reviewer.carry_forward = _may_carry_forward(settings, report)
    try:
        result = asyncio.run(reviewer.review(args.pr))
    except SessionCapError as exc:
        _fail_cap(exc, log, report)
    except Exception as exc:
        log.exception("Review failed")
        # on-error: warn allows an error only before any session answered with
        # a finding (answerable.onerror).
        kind = None
        if getattr(reviewer, "findings_seen", True) is False:
            kind = allowed_error(exc, stage=getattr(reviewer, "stage", None))
        _fail(report, type(exc).__name__, allowed=_allow_error(settings, report, log, kind))

    head_sha = getattr(result, "head_sha", None)
    if is_commit_sha(head_sha):
        report.reviewed_sha = head_sha
    carried = getattr(result, "carried_forward", None)
    if isinstance(carried, CarriedForward):
        _finish_carried_forward(result, carried, log, report, settings)
        return
    _note_checkout(result, report)
    report.unusable_passes = [str(name) for name in result.unusable]
    unreviewed = getattr(result, "unreviewed", None)
    if isinstance(unreviewed, Unreviewed):
        report.files_left_out = len(unreviewed.omitted)
        report.files_cut_short = len(unreviewed.cut)
    size_reported = _report_unreviewed(unreviewed, log, report)
    if report.exports is not None and report.exports.wants_findings:
        report.ledger = FindingsLedger.of_review(result)
    disputed_matches = _disputed_matches(result)
    report.findings = len(result.findings) + len(result.persisting) + len(disputed_matches)
    for label, count in (
        ("Refuted by verification", len(result.refuted)),
        ("Revised by verification", len(result.revised)),
        ("Already raised on the PR", len(result.duplicates)),
        ("Still broken on resolved threads", len(result.persisting)),
        # A thread with several disputes judged has an entry for each.
        ("Fixed in the current code", len({ft.thread.thread_id for ft in result.fixed})),
    ):
        if count:
            report.count(label, count)
    _note_rule_refutations(result, report)
    _note_suppressed(result, log, report)
    _note_linked_issues(result, log, report)
    if result.unusable:
        # Set first, so posted findings or a posting failure override it.
        report.failure_reason = "unusable_answer"
        log.error(
            "Failing review: Claude's answer was unusable twice in: %s",
            ", ".join(result.unusable),
        )

    if result.refuted or result.revised:
        log.info(
            "Adversarial verification dropped %d and revised %d of %d finding(s)",
            len(result.refuted), len(result.revised),
            len(result.refuted) + len(result.findings) + len(result.duplicates)
            + len(result.persisting) + len(disputed_matches),
        )
    if result.duplicates:
        log.info(
            "Dedupe dropped %d finding(s) already raised on the PR",
            len(result.duplicates),
        )
    if result.persisting:
        log.info(
            "Dedupe matched %d bug(s) to resolved threads they still affect",
            len(result.persisting),
        )
    if disputed_matches:
        log.info(
            "Dedupe matched %d finding(s) to threads whose last reply disputes them",
            len(disputed_matches),
        )
    if result.fixed:
        log.info(
            "Fix check found %d open thread(s) fixed in the current code or rightly disputed",
            len({ft.thread.thread_id for ft in result.fixed}),
        )
    rejected = list(getattr(result, "rejected", None) or [])
    if rejected:
        log.info("Fix check found %d dispute(s) that the code contradicts", len(rejected))
    _note_trusted_file_edits(result, log, report)
    _note_sensitive_paths(result, settings, log, report)
    _note_coverage(result, log, report, size_reported=size_reported)
    _note_incomplete(result, log, report)
    _note_rewritten(reviewer, report)

    if args.dry_run:
        _finish_dry_run(args, reviewer, report, result, settings)
        return

    try:
        post_result = reviewer.post_review(
            args.pr, result.findings, result.summary,
            diff=result.diff or None,
            persisting=result.persisting,
            fixed=result.fixed,
            head_sha=report.reviewed_sha,
            complete=getattr(result, "complete", False) is True,
            coverage=getattr(result, "coverage", None),
            suppressed=[finding for finding, _ in _suppressed(result)],
            disputed_matches=disputed_matches,
            duplicates=_duplicates(result),
            unreviewed=getattr(result, "unreviewed", None),
            rejected=getattr(result, "rejected", None),
        )
    except Exception as exc:
        log.exception("Failed to post review comment")
        # Print to CI log as fallback
        _say(f"Summary: {result.summary}")
        for f in result.findings:
            _say(f"  [{f.severity}] {f.file}:{f.line} — {f.title}: {f.description}")
        _record_partly_posted(report, getattr(reviewer, "partly_posted", None))
        _fail(report, type(exc).__name__)  # infrastructure failure — surface in CI

    if report.ledger is not None:
        report.ledger.settle(**{
            "posted": post_result.posted, "reopened": post_result.reopened,
            "tracked": post_result.filtered, "existing-thread": post_result.skipped,
            "escalated": post_result.disputed, "capped": getattr(post_result, "capped", None),
        })
    actioned = post_result.posted + post_result.reopened
    # A reopened thread is a bug, which always blocks; a posted finding blocks
    # at fail_on or above, unless it is pre-existing under
    # pre_existing = "non-blocking".
    blocking = _blocking(settings, post_result.posted, post_result.reopened)
    report.posted = len(actioned)
    report.blocking = len(blocking)
    report.posted_items = [ReportItem.of_finding(f) for f in actioned]
    _note_capped(getattr(post_result, "capped", None), log, report)
    _note_hold_audit(
        getattr(post_result, "audited", None), log, report, capped=getattr(post_result, "capped", None),
    )
    for label, count in (
        ("Tracked by open issues", len(post_result.filtered)),
        ("Matched an existing thread", len(post_result.skipped)),
        ("Escalated to an issue", len(post_result.disputed)),
        ("Threads resolved as fixed", len(post_result.resolved)),
        ("Fixed threads GitHub refused to resolve", len(post_result.unresolvable)),
    ):
        if count:
            report.count(label, count)

    if post_result.disputed:
        log.info(
            "Escalated %d disputed finding(s) to GitHub issues on PR #%d",
            len(post_result.disputed), args.pr,
        )

    if post_result.filtered:
        log.info(
            "Skipped %d finding(s) already tracked by open issues",
            len(post_result.filtered),
        )

    if post_result.resolved:
        log.info(
            "Resolved %d review thread(s) whose defect is fixed or whose dispute is right",
            len(post_result.resolved),
        )

    if post_result.rejected:
        log.warning(
            "Replied on %d review thread(s) that the code contradicts the dispute; they need another answer",
            len(post_result.rejected),
        )

    # A refused resolve does not fail the run (resolving is best-effort), but
    # it must not pass unnoticed either: the fixed threads stay open.
    if post_result.unresolvable:
        message = (
            f"Could not resolve {len(post_result.unresolvable)} review thread(s) "
            "whose defect is fixed or whose dispute is right; they stay open. If GitHub refused the "
            "resolve as FORBIDDEN, give the token contents: write as well as "
            "pull-requests: write."
        )
        log.warning("%s", message)
        report.annotate("warning", "unresolvable", message)

    if post_result.skipped:
        log.info(
            "Skipped %d finding(s) with existing review threads",
            len(post_result.skipped),
        )
    _check_tampering(reviewer, args.pr, log, report)

    # Fail when the reviewer produced a blocking comment: a finding at
    # fail_on or above that was newly posted, or a bug flagged as persisting
    # on a resolved thread, must be addressed before the PR proceeds.
    # Findings already tracked by open issues (filtered), escalated to issues
    # (disputed), or matching an existing review thread (skipped) are not
    # freshly produced, so they do not block.  Nor does a pre-existing
    # finding under pre_existing = "non-blocking".
    if len(actioned) > len(blocking):
        log.info(
            "%d posted finding(s) do not block (below fail-on, or pre-existing under "
            "pre-existing: non-blocking)",
            len(actioned) - len(blocking),
        )
    inputs = _exit_inputs(
        "review", settings, report, result, unusable=bool(result.unusable),
        blocking_posted=len(blocking),
    )
    decision = decide_exit(inputs)
    _note_failure(report, inputs, decision)
    if blocking and decision.result is Result.FAILED_FINDINGS:
        log.error(
            "Failing review: %d comment(s) posted on PR #%d",
            len(blocking), args.pr,
        )
    elif blocking and not decision.code:
        log.warning(
            "%d blocking comment(s) posted on PR #%d; %s, so the review passes",
            len(blocking), args.pr, _why_not_failing(settings),
        )
    _exit(report, decision, always=False)


def _may_carry_forward(settings: Settings, report: RunReport) -> bool:
    """Whether this run may carry the last review's verdict forward
    (:mod:`answerable.carry`): a review (never a dry run) on a pull request
    event, at its first attempt, without ``full-review``, with a marker key.

    A re-run (``GITHUB_RUN_ATTEMPT`` above 1, as ``/answerable review`` makes)
    always reviews afresh.
    """
    return (
        report.mode == "review"
        and os.environ.get("GITHUB_EVENT_NAME") in CARRY_EVENTS
        and os.environ.get("GITHUB_RUN_ATTEMPT") == "1"
        and settings.get_bool("full_review") is not True
        and bool(settings.get_str("marker_key"))
    )


def _finish_carried_forward(
    result: Any, carried: CarriedForward, log: logging.Logger, report: RunReport,
    settings: Settings,
) -> None:
    """End a review whose verdict was carried forward: nothing posted, and
    the run passes (``carried-forward``)."""
    report.findings = 0
    report.posted = 0
    report.blocking = 0
    report.carried_forward_from = carried.review_id
    _note_trusted_file_edits(result, log, report)
    _note_sensitive_paths(result, settings, log, report)
    message = (
        f"No Claude session ran: review {carried.review_id} reviewed this same diff in full, "
        "with the same settings and merge base, so its verdict was carried forward and "
        "nothing was posted. Its findings stay on the pull request, and the replies check "
        "still needs an answer to each. Re-run the job, or set full-review, to review afresh."
    )
    log.info("%s", message)
    report.annotate("notice", "carried-forward", message)
    _exit(report, decide_exit(ExitInputs(mode="review", carried_forward=True)), always=False)


def _note_failure(report: RunReport, inputs: ExitInputs, decision: ExitDecision) -> None:
    """Name why a finished review fails, or would fail under observe.

    Under observe the reason is the one the same run fails on without it,
    so it names what observe kept from failing.  Blocking findings win over
    an unusable answer, as they always have.  A dispute the fix check left
    out past the permission budget wins over them
    (:func:`~answerable.gate.decide_exit` gives ``failed-incomplete``, or
    ``failed-error`` beside an unusable answer), and so does an incomplete
    review under ``fail_on_incomplete`` (the result stays
    ``failed-findings``, or ``failed-error``): a workflow that passes the
    review on ``findings`` leaves them to the replies check, which holds
    only the findings posted, so it must still fail it.
    """
    cause = decision.result
    if cause is Result.OBSERVE_WOULD_FAIL:
        cause = decide_exit(replace(inputs, observe=False)).result
    if inputs.blocking_posted and cause in (Result.FAILED_FINDINGS, Result.FAILED_ERROR):
        # Unjudged here means an unusable answer failed the run first.
        held = inputs.unjudged or (inputs.incomplete and inputs.fail_on_incomplete)
        report.failure_reason = "incomplete" if held else "findings"
    elif report.failure_reason is not None:
        return
    elif cause is Result.FAILED_INCOMPLETE:
        report.failure_reason = "incomplete"


def _blocking(settings: Settings | None, posted: list[Any], reopened: list[Any]) -> list[Any]:
    """The *posted* findings that block (:class:`GatePolicy`), and every *reopened* one.

    A thread is reopened only for a bug, which blocks at every ``fail_on``,
    or for a finding that blocks where the open thread it repeats does not.
    """
    gate = GatePolicy.from_settings(settings)
    noise = NoisePolicy.from_settings(settings if isinstance(settings, Settings) else Settings())
    return [*(f for f in noise.blocking(posted) if gate.blocks_finding(f)), *reopened]


def _why_not_failing(settings: Settings | None) -> str:
    gate = GatePolicy.from_settings(settings)
    return "observe is on" if gate.observe else "fail-on-new-findings is off"


def _exit_inputs(
    mode: Mode, settings: Settings | None, report: RunReport, result: Any, **facts: Any,
) -> ExitInputs:
    """:class:`ExitInputs` for a review or dry run that finished, with the gate policy."""
    gate = GatePolicy.from_settings(settings)
    # Incomplete is what the review did not read: the diff, or a pass after
    # it stopped at a cap.  An answer unusable twice fails the run on its own
    # (decide_exit), and is not incomplete beside findings.
    incomplete = (
        getattr(result, "covered", getattr(result, "complete", False)) is not True
        or report.coverage_complete is False or bool(report.incomplete)
    )
    # A dispute the fix check left out past the permission budget still
    # answers its thread, so it fails the review whatever
    # fail-on-incomplete says: the budget never relaxes the gate (X5).
    unjudged = _DISPUTES_LEFT_OUT in report.incomplete
    if unjudged:
        effect, remedy = _dispute_check_text(result)
        logging.getLogger("answerable.cli").log(
            logging.WARNING if gate.observe else logging.ERROR,
            "The fix check left a dispute unchecked while someone was past the "
            "permission budget, which fails the review whatever fail-on-incomplete says: "
            "%s. %s", effect, remedy,
        )
    elif incomplete and gate.fail_on_incomplete:
        logging.getLogger("answerable.cli").log(
            logging.WARNING if gate.observe else logging.ERROR,
            "The review is incomplete and fail-on-incomplete is on",
        )
    return ExitInputs(
        mode=mode, incomplete=incomplete, unjudged=unjudged, observe=gate.observe,
        fail_on_new_findings=gate.fail_on_new_findings,
        fail_on_incomplete=gate.fail_on_incomplete, **facts,
    )


def _disputed_matches(result: Any) -> list[Any]:
    """The findings dedupe matched to a disputed thread of the reviewer's own
    (``ReviewResult.disputed_matches``), which posting escalates to an issue."""
    matches = getattr(result, "disputed_matches", None)
    return [item for item in matches if hasattr(item, "finding")] if isinstance(matches, list) else []


def _duplicates(result: Any) -> list[Any]:
    """The findings dedupe dropped as repeating an item on the pull request
    (``ReviewResult.duplicates``), which the hold audit re-checks."""
    items = getattr(result, "duplicates", None)
    return [item for item in items if hasattr(item, "finding")] if isinstance(items, list) else []


def _note_hold_audit(
    audited: object, log: logging.Logger, report: RunReport, *, capped: object = None,
) -> None:
    """Count, by reason, and list the findings the hold audit posted
    (``PostReviewResult.audited``) after a step had held them back.

    One that ``max_findings`` then left out (in *capped*) was not posted: it
    is counted and listed with the capped findings (:func:`_note_capped`)
    instead.
    """
    if not isinstance(audited, list):
        return
    left_out = {id(f) for f in capped} if isinstance(capped, list) else set()
    restored = 0
    for entry in audited:
        reason = getattr(entry, "reason", None)
        if reason not in HOLD_REASONS:
            continue
        if id(getattr(entry, "finding", None)) in left_out:
            restored += 1
            continue
        report.hold_audit[reason] = report.hold_audit.get(reason, 0) + 1
        report.hold_audit_items.append(ReportItem.of_finding(entry.finding, label=reason))
    if report.hold_audit:
        log.info(
            "The hold audit posted %d finding(s) a step had held back: %s",
            sum(report.hold_audit.values()),
            ", ".join(f"{count} {HOLD_REASONS[reason]}" for reason, count in report.hold_audit.items()),
        )
    if restored:
        log.info(
            "The hold audit restored %d more finding(s) a step had held back, which "
            "max-findings left out", restored,
        )


def _dry_run_audit(
    reviewer: PRReviewer,
    pr: int,
    result: Any,
    withheld: list[WithheldFinding],
    reopening: set[str],
) -> list[Any]:
    """The findings the hold audit would post (:meth:`PRReviewer._audit_holds`),
    of *withheld* and the dedupe's duplicates, in a dry run."""
    entries = [*withheld, *(WithheldFinding(d.finding, "duplicate", d) for d in _duplicates(result))]
    audited = reviewer._audit_holds(pr, entries, reopening=reopening, escalating=True)
    return audited if isinstance(audited, list) else []


def _suppressed(result: Any) -> list[tuple[Any, str]]:
    """``(finding, reason)`` of each finding the noise settings held back
    (``ReviewResult.suppressed``)."""
    held = getattr(result, "suppressed", None)
    if not isinstance(held, list):
        return []
    return [
        (item.finding, item.reason) for item in held
        if getattr(item, "reason", None) in SUPPRESS_REASONS and hasattr(item, "finding")
    ]


def _note_suppressed(result: Any, log: logging.Logger, report: RunReport) -> None:
    """Count the findings the noise settings held back, by reason, and list them."""
    for finding, reason in _suppressed(result):
        report.suppressed[reason] = report.suppressed.get(reason, 0) + 1
        report.not_posted_items.append(ReportItem.of_finding(finding, label=reason))
    if report.suppressed:
        log.info(
            "Noise settings held back %d finding(s): %s", sum(report.suppressed.values()),
            ", ".join(f"{count} {NOISE_REASON_TEXT[reason]}" for reason, count in report.suppressed.items()),
        )


def _note_capped(capped: object, log: logging.Logger, report: RunReport) -> None:
    """Count and list the new findings left out past ``max_findings``."""
    if not isinstance(capped, list) or not capped:
        return
    report.capped = len(capped)
    report.not_posted_items += [ReportItem.of_finding(f, label=CAPPED_REASON) for f in capped]
    log.info("Left out %d new finding(s) past max-findings", len(capped))


def _note_rule_refutations(result: Any, report: RunReport) -> None:
    """Count the refutations citing each exclusion or learning, in the summary and the record."""
    for refuted in result.refuted:
        rule = getattr(refuted, "rule", None)
        if isinstance(rule, str) and rule:
            report.refuted_by_rule[rule] = report.refuted_by_rule.get(rule, 0) + 1
    for rule, count in report.refuted_by_rule.items():
        report.count(f"Refuted citing {rule}", count)


def _note_linked_issues(result: Any, log: logging.Logger, report: RunReport) -> None:
    """Record how many linked issues the review read (``linked_issues = "on"``)."""
    read = getattr(result, "linked_issues", None)
    elsewhere = getattr(result, "linked_issues_elsewhere", None)
    if isinstance(read, int) and not isinstance(read, bool):
        report.linked_issues = read
        if read:
            report.count("Linked issues read", read)
    if isinstance(elsewhere, int) and not isinstance(elsewhere, bool) and elsewhere:
        log.info("%d linked issue(s) in other repositories were not read", elsewhere)


def _listed_paths(result: Any) -> frozenset[str]:
    """Every path the list of changed files named, when GitHub refused the
    diff and it was built from that list (``result.listed_paths``): the files
    the list gave no patch for are not in ``result.diff``."""
    listed = getattr(result, "listed_paths", None)
    if not isinstance(listed, set | frozenset):
        return frozenset()
    return frozenset(path for path in listed if isinstance(path, str))


def _note_trusted_file_edits(result: Any, log: logging.Logger, report: RunReport) -> None:
    """Say once that the PR's edits to files read from the default branch wait for the merge."""
    diff = getattr(result, "diff", None)
    changed = changed_trusted_files(
        diff if isinstance(diff, str) else None, report.trusted_paths, listed=_listed_paths(result),
    )
    if not changed:
        return
    names = ", ".join(changed)
    message = (
        f"Changes to {names} apply after merge; this run read the default "
        "branch's version."
    )
    log.info("%s", safe_log(message))
    report.annotate(
        "notice", "trusted-files", message,
        note=(
            f"Changes to {', '.join(md_code(name) for name in changed)} apply after "
            "merge; this run read the default branch's version."
        ),
    )


def _note_checkout(result: Any, report: RunReport) -> None:
    """Warn once when the sessions' checkout is not the reviewed head commit."""
    state = getattr(result, "checkout", None)
    if state not in ("other", "unknown"):
        return
    message = (
        "The working directory is not the pull request's head commit"
        + ("" if state == "other" else " (git could not tell)")
        + ", so the review may have read other code and the fix check was skipped. "
        "Check out the pull request's head, or its merge commit, before Answerable runs."
    )
    report.annotate("warning", "checkout", message)


# Sensitive paths listed in a warning; the rest are counted.
_SENSITIVE_SHOWN = 20


def _note_sensitive_paths(
    result: Any, settings: Settings, log: logging.Logger, report: RunReport,
) -> None:
    """Warn once that the pull request changes sensitive paths (``sensitive_paths_policy`` flag).

    Every path the diff touches is checked, before any filtering, and every
    path the list of changed files named when the diff was built from it
    (:func:`_listed_paths`), so a file it gave no patch for counts too.
    """
    if settings.get_str("sensitive_paths_policy") != "flag":
        return
    diff = getattr(result, "diff", None)
    paths = (diff_paths(diff) if isinstance(diff, str) else set()) | _listed_paths(result)
    changed = OutputPolicy.from_settings(settings).sensitive.select(sorted(paths))
    if not changed:
        return
    shown = changed[:_SENSITIVE_SHOWN]
    more = f" and {len(changed) - len(shown)} more" if len(changed) > len(shown) else ""
    message = (
        f"This pull request changes {len(changed)} sensitive path(s): "
        f"{', '.join(shown)}{more}. Review these changes yourself: they can change "
        "how CI, dependencies or the review itself behave."
    )
    log.warning("%s", message)
    report.count("Sensitive paths changed", len(changed))
    report.annotate(
        "warning", "sensitive-paths", safe_log(message),
        note=(
            f"Sensitive paths changed: {', '.join(md_code(path) for path in shown)}{more}."
        ),
    )


def _note_rewritten(reviewer: Any, report: RunReport) -> None:
    """Count the model-written strings that cleaning changed."""
    policy = getattr(reviewer, "output_policy", None)
    count = getattr(policy, "rewritten", None)
    if isinstance(count, int) and not isinstance(count, bool) and count > 0:
        report.count("Model text rewritten for safety", count)


# Files a dry run lists under each coverage line; the rest are counted.
_COVERAGE_SHOWN = 50


def _say_listing(items: list[tuple[str, str]]) -> None:
    for reason, path in items[:_COVERAGE_SHOWN]:
        _say(f"  [{reason}] {path}")
    if len(items) > _COVERAGE_SHOWN:
        _say(f"  and {len(items) - _COVERAGE_SHOWN} more")


def _say_coverage(coverage: object) -> None:
    """Print the files a dry run's review did not read, by reason."""
    if not isinstance(coverage, Coverage):
        return
    if coverage.not_reviewed:
        counts = ", ".join(
            f"{REASON_TEXT.get(reason, reason)}: {n}" for reason, n in coverage.by_reason().items()
        )
        _say(f"Not reviewed: {coverage.not_reviewed} file(s) ({counts})")
        _say_listing([(reason, path) for path, reason in [*coverage.omitted, *coverage.excluded]])
    if coverage.truncated:
        _say(f"Reviewed in part: {len(coverage.truncated)} file(s)")
        _say_listing([("truncated", path) for path in coverage.truncated])


def _once(entries: list[Any]) -> list[Any]:
    """*entries* (fix-check settlements), the first for each thread."""
    seen: set[object] = set()
    kept: list[Any] = []
    for entry in entries:
        key = entry.thread.thread_id
        if key not in seen:
            seen.add(key)
            kept.append(entry)
    return kept


def _dry_run_disputes(
    reviewer: PRReviewer, pr: int, result: Any,
) -> tuple[str, list[Any], list[Any], list[Any], list[Any]]:
    """What a real run would do with the fix check's dispute verdicts, each
    thread once: the heading for the right ones it would act on, those, the
    right ones it would not (the posting-time check of an acceptance,
    :meth:`~answerable.review.PRReviewer._judged_dispute_stands`, voids a
    dispute after anything by someone past the permission budget, or after
    a copy of one of the reviewer's notes by someone who can't answer, which
    judging passes over), split as the real run's log tells them apart
    (:meth:`~answerable.review.PRReviewer._past_budget_on`), and the wrong
    ones it would reply to.  With the reviewer's identity unknown it answers
    a right one and leaves the thread open."""
    log = logging.getLogger("answerable.cli")
    right = [ft for ft in result.fixed if ft.disputed]
    wrong = _once(list(getattr(result, "rejected", None) or []))
    try:
        ctx = reviewer._trust_context(pr)
        stands = [ft for ft in right if reviewer._judged_dispute_stands(ft, ft.thread, ctx)]
        left_open = ctx.reviewer is None
    except Exception:
        log.debug("Re-checking the dispute verdicts for the dry run raised", exc_info=True)
        stands, left_open = right, False
    accepted = _once(stands)
    taken = {ft.thread.thread_id for ft in accepted}
    acted = {id(ft) for ft in stands}
    not_accepted = _once([ft for ft in right if id(ft) not in acted and ft.thread.thread_id not in taken])
    budget = [ft for ft in not_accepted if reviewer._past_budget_on(ft.thread)]
    copied = [ft for ft in not_accepted if not reviewer._past_budget_on(ft.thread)]
    heading = "Rightly disputed (would reply and leave it open)" if left_open else "Rightly disputed (would resolve)"
    return heading, accepted, budget, copied, wrong


def _finish_dry_run(
    args: argparse.Namespace,
    reviewer: PRReviewer,
    report: RunReport,
    result: Any,
    settings: Settings | None = None,
) -> None:
    """Print what a real run would post, and exit as it would."""
    log = logging.getLogger("answerable.cli")
    noise = NoisePolicy.from_settings(settings if isinstance(settings, Settings) else Settings())
    # Apply the same filtering as the real run so the exit code matches.
    # _categorize_by_thread_state skips findings with existing unresolved
    # review threads (it needs all of them, to pair each thread with one);
    # _filter_tracked_findings removes the ones already tracked by open
    # GitHub issues.  Any finding that survives both filters (i.e. would
    # actually be posted or cause a reopen) triggers exit 1, regardless of
    # severity.
    # Bugs the dedupe matched to one of the reviewer's own resolved threads
    # would get a reply and reopen it, so they count too unless an open issue
    # tracks them.
    # max_findings caps the new posts as post_review does, and a
    # pre-existing new post does not block under pre_existing = "non-blocking".
    persisting = [p.finding for p in result.persisting]
    # A real run escalates these to an issue; a dry run escalates nothing,
    # so they are left to their threads, as is a disputed finding the title
    # matcher ties to its thread.
    disputed_matches = _disputed_matches(result)
    capped: list[Any] = []
    skipped: list[Any] = []
    tracked: list[Any] = []
    audited: list[Any] = []
    # A thread whose dispute the fix check judged escalates nothing in this
    # run, as in post_review.
    reviewer._judged_threads = frozenset(
        entry.thread.thread_id
        for entry in [*getattr(result, "fixed", []), *(getattr(result, "rejected", None) or [])]
        if getattr(entry, "disputed", False) is True
    )
    try:
        reopening: set[str] = set()
        if result.findings:
            new_findings, skipped, reopen = reviewer._categorize_by_thread_state(
                args.pr, result.findings,
            )
        else:
            new_findings, skipped, reopen = [], [], []
        raised = [*new_findings, *(f for f, _ in reopen)]
        kept = reviewer._filter_tracked_findings(raised, args.pr) if raised else []
        tracked = [f for f in raised if f not in kept]
        new_findings = [f for f in new_findings if f in kept]
        reopened = [f for f, _ in reopen if f in kept]
        reopening |= {t.thread_id for f, t in reopen if f in kept}
        if persisting:
            kept = reviewer._filter_tracked_findings(persisting, args.pr)
            reopened += kept
            tracked += [f for f in persisting if f not in kept]
            reopening |= {
                p.thread.thread_id for p in result.persisting
                if p.finding in kept and getattr(p, "thread", None) is not None
            }
        # The hold audit, as posting runs it (answerable.holds): a blocking
        # finding a step held back is posted unless a trusted record holds it.
        audited = _dry_run_audit(reviewer, args.pr, result, [
            *(WithheldFinding(f, "tracked") for f in tracked),
            *(WithheldFinding(f, "existing-thread") for f in skipped),
            *(WithheldFinding(d.finding, "escalated", d) for d in disputed_matches),
        ], reopening)
        back = {id(a.finding) for a in audited}
        skipped = [f for f in skipped if id(f) not in back]
        tracked = [f for f in tracked if id(f) not in back]
        disputed_matches = [d for d in disputed_matches if id(d.finding) not in back]
        new_findings, capped = noise.cap([*new_findings, *(a.finding for a in audited)])
    except Exception:
        log.exception("Dry-run filtering failed; falling back to raw findings")
        new_findings, reopened, capped = list(result.findings), list(persisting), []
        skipped, tracked, audited = [], [], []
    if report.ledger is not None:
        report.ledger.settle(**{
            "posted": new_findings, "reopened": reopened, "capped": capped,
            "existing-thread": [*skipped, *(d.finding for d in disputed_matches)], "tracked": tracked,
        })
    actioned = [*new_findings, *reopened]
    blocking = _blocking(settings, new_findings, reopened)

    _say(f"Summary: {result.summary}")
    _say_coverage(getattr(result, "coverage", None))
    _say(f"Findings: {len(result.findings)}")
    for f in result.findings:
        _say(f"  [{f.severity}] {f.file}:{f.line} — {f.title}")
    if result.refuted:
        _say(f"Refuted by verification: {len(result.refuted)}")
        for r in result.refuted:
            f = r.finding
            rule = getattr(r, "rule", None)
            citing = f" (citing {rule})" if isinstance(rule, str) and rule else ""
            _say(f"  [{f.severity}] {f.file}:{f.line} — {f.title}{citing}: {r.reason}")
    if result.revised:
        _say(f"Revised by verification: {len(result.revised)}")
        for rv in result.revised:
            o, n = rv.original, rv.revised
            _say(
                f"  [{o.severity}] {o.file}:{o.line} — {o.title} → "
                f"[{n.severity}] {n.file}:{n.line} — {n.title}: {rv.reason}"
            )
    if result.persisting:
        _say(f"Still broken on resolved threads (would reopen): {len(result.persisting)}")
        for pf in result.persisting:
            f = pf.finding
            _say(
                f"  [{f.severity}] {f.file}:{f.line} — {f.title} "
                f"(reopens {pf.existing}): {pf.reason}"
            )
    if result.duplicates:
        _say(f"Already raised on the PR: {len(result.duplicates)}")
        for d in result.duplicates:
            f = d.finding
            _say(
                f"  [{f.severity}] {f.file}:{f.line} — {f.title} "
                f"(repeats {d.existing}): {d.reason}"
            )
    if disputed_matches:
        _say(f"Disputed on its thread (a real run escalates it to an issue): {len(disputed_matches)}")
        for d in disputed_matches:
            f = d.finding
            _say(
                f"  [{f.severity}] {f.file}:{f.line} — {f.title} "
                f"(disputed on {d.existing}): {d.reason}"
            )
    # Settling a thread posts no finding, so it never fails the run.
    right_heading, right, not_read, copied, wrong = _dry_run_disputes(reviewer, args.pr, result)
    for heading, settled in (
        ("Fixed in the current code (would resolve)", [ft for ft in result.fixed if not ft.disputed]),
        (right_heading, right),
        ("Rightly disputed, not accepted (someone's permission was not read)", not_read),
        ("Rightly disputed, not accepted (a copy of the reviewer's note came after it)", copied),
        ("Wrongly disputed (would reply)", wrong),
    ):
        if settled:
            _say(f"{heading}: {len(settled)}")
        for ft in settled:
            t = ft.thread
            where = f"{t.path}:{t.line}" if t.line else t.path
            title = _extract_thread_title(t.body or "") or "(untitled)"
            _say(f"  {where} — {title}: {ft.reason}")
    # One max-findings leaves out is listed with the noise settings' below.
    left_out = {id(f) for f in capped}
    shown = [a for a in audited if id(a.finding) not in left_out]
    if shown:
        _say(f"Posted by the hold audit (a step held it back): {len(shown)}")
        for a in shown:
            f = a.finding
            _say(f"  [{f.severity}] {f.file}:{f.line} — {f.title} ({HOLD_REASONS.get(a.reason, a.reason)})")
    held = [*_suppressed(result), *((f, CAPPED_REASON) for f in capped)]
    if held:
        _say(f"Not posted by the noise settings: {len(held)}")
        for f, reason in held:
            _say(f"  [{f.severity}] {f.file}:{f.line} — {f.title} ({NOISE_REASON_TEXT.get(reason, reason)})")
    report.posted = 0
    report.blocking = len(blocking)
    report.posted_heading = "Would be posted or reopened"
    report.posted_items = [ReportItem.of_finding(f) for f in actioned]
    _note_capped(capped, log, report)
    _note_hold_audit(audited, log, report, capped=capped)
    inputs = _exit_inputs(
        "dry-run", settings, report, result, unusable=bool(result.unusable),
        blocking_posted=len(blocking),
    )
    decision = decide_exit(inputs)
    _note_failure(report, inputs, decision)
    _exit(report, decision, always=True)


def _check_tampering(
    reviewer: PRReviewer, pr: int, log: logging.Logger, report: RunReport,
) -> None:
    """Report tampering with the reviewer's own objects; review mode never fails on it."""
    try:
        tampering = reviewer.check_tampering(pr)
    except Exception:
        log.warning(
            "Could not check Answerable's own reviews and comments for edits by others",
            exc_info=True,
        )
        return
    _note_tampering(tampering, log, report)


def _note_tampering(tampering: object, log: logging.Logger, report: RunReport) -> bool | None:
    """Log and report *tampering* (:func:`answerable.trust.find_tampering`).

    Returns whether anything was found, or ``None`` when it could not be
    checked (the reviewer's identity is unknown).  Anything but a list or
    ``None`` is ignored.
    """
    if tampering is None:
        log.warning(
            "Could not tell who the reviewer is, so its own reviews and comments "
            "were not checked for edits by others",
        )
        return None
    if not isinstance(tampering, list):
        return False
    found = [t for t in tampering if isinstance(t, Tampering)]
    if not found:
        return False
    for item in found:
        log.warning("Changed by someone else: %s — %s", safe_log(item.where), safe_log(item.detail))
    report.count("Changed by someone else", len(found))
    kinds = sorted({item.kind for item in found})
    report.annotate(
        "warning", "tamper",
        f"Someone other than Answerable changed {len(found)} of its own reviews or "
        f"comments ({', '.join(kinds)}). See the log.",
    )
    return True


def _run_replies(
    args: argparse.Namespace,
    reviewer: PRReviewer,
    log: logging.Logger,
    report: RunReport,
    settings: Settings | None = None,
) -> None:
    """The reply-coverage audit: no review, no model call, nothing posted."""
    # Check-only mode: skip the diff review and posting entirely. This is a
    # read-only audit of reply state — it makes no model call and posts
    # nothing, so reviewer.review / asyncio.run never run.
    try:
        # The commit the event names is the one this run's check is posted
        # on; the pull request's head may have moved on since.
        reviewer.event_head = events.pull_request_head()
        unreplied_report = reviewer.find_unreplied_comments(args.pr)
    except Exception as exc:
        log.exception("Reply-coverage check failed")
        # A permission that can't be read names the login on its first line.
        text = str(exc) or repr(exc)
        why = text.splitlines()[0] if text.splitlines() else text
        report.annotate(
            "error", "replies-failed", _ascii(f"Reply-coverage check failed: {_one_line(why, 300)}"),
            note="The reply-coverage check failed. See the log.",
        )
        _fail(report, type(exc).__name__)  # infrastructure failure — surface in CI

    gate = GatePolicy.from_settings(settings)
    for thread in unreplied_report.inline:
        title = _extract_thread_title(thread.body or "") or "(untitled)"
        log.error(
            "Unreplied inline comment: %s — %s",
            _one_line(str(thread.path), 200), _one_line(title, 120),
        )
        report.unanswered_items.append(ReportItem(
            label="inline",
            location=f"{thread.path}:{thread.line}" if thread.line else str(thread.path),
            title=title,
        ))
    for finding in unreplied_report.overflow:
        handle = _answer_handle(finding)
        log.error(
            "Unreplied overflow comment: %s %s:%d",
            _one_line(handle, 40), _one_line(str(finding.file), 200), finding.line,
        )
        note = _OVERFLOW_ACK_NOTES.get(unreplied_report.overflow_notes.get(handle, ""))
        if note:
            log.error("  %s: %s", _one_line(handle, 40), note)
        report.unanswered_items.append(ReportItem(
            label="overflow",
            location=f"{finding.file}:{finding.line}",
            title=f"{handle} {finding.title}",
        ))
    room = _MAX_ANNOTATIONS
    if unreplied_report.overflow:
        # An overflow finding has no thread, so nothing on the PR shows
        # what an answer looks like or why one was not counted.
        log.error("%s", _OVERFLOW_ANSWER_HELP)
        report.annotate("error", "overflow-help", _OVERFLOW_ANSWER_HELP)
        room -= 1
    # Why each is unanswered, and which words would answer it.
    _report_unanswered(unreplied_report, log, gate, room=room)
    quiet = _note_non_blocking(unreplied_report, log, report)
    _note_other_marker_writers(unreplied_report, log, report)
    withheld = _items(getattr(unreplied_report, "withheld", []), int)
    displaced = _items(getattr(unreplied_report, "displaced", []), int)
    forks = _items(getattr(unreplied_report, "forks", []), int)
    report.withheld_prs = withheld
    report.displaced_prs = displaced
    report.fork_prs = forks

    unreplied = len(unreplied_report.inline) + len(unreplied_report.overflow)
    report.findings = unreplied + quiet
    report.unanswered = unreplied + quiet
    report.blocking = unreplied
    report.posted = 0
    if unreplied:
        report.failure_reason = "unanswered_findings"
        log.log(
            logging.WARNING if gate.observe else logging.ERROR,
            "%s: %d unanswered finding(s) on PR #%d",
            "Would fail (observe is on)" if gate.observe else "Failing check",
            unreplied, args.pr,
        )
    else:
        log.info("No blocking unanswered findings on PR #%d", args.pr)
    # Observe never relaxes a pull request of the other origin at this commit
    # (decide_exit), so it names the failure even with unanswered findings.
    if ((withheld or displaced or forks) and not unreplied) or ((displaced or forks) and gate.observe):
        report.failure_reason = "withheld"
    if withheld:
        log.log(
            logging.WARNING if gate.observe else logging.ERROR,
            "Other open pull requests at this head commit have blocking unanswered "
            "findings: %s", ", ".join(f"#{n}" for n in withheld),
        )
    if displaced:
        log.error("%s", _DISPLACED_HELP.format(numbers=", ".join(f"#{n}" for n in displaced)))
    if forks:
        log.error("%s", _FORKS_HELP.format(numbers=", ".join(f"#{n}" for n in forks)))
    tampered = _note_tampering(getattr(unreplied_report, "tampering", False), log, report)
    fail_on_tamper = (
        isinstance(settings, Settings) and settings.get_str("tamper_check") == "fail"
        and tampered is not False
    )
    if fail_on_tamper:
        # Set last, so it names why the run failed even with unanswered findings.
        report.failure_reason = "tampered"
        log.error(
            "Failing review: tamper-check is fail and %s",
            "Answerable's own reviews or comments were changed by someone else"
            if tampered else "they could not be checked",
        )
    _exit(report, decide_exit(ExitInputs(
        mode="replies", blocking_unanswered=unreplied, tampered=fail_on_tamper,
        withheld=len(withheld), displaced=len(set(displaced) | set(forks)), observe=gate.observe,
    )), always=True)


# What restores the review check of a pull request from this repository that
# a fork's skipped review job stood in for (_DISPLACED_HELP, _FORKS_HELP).
_RESTORE_REVIEW_HELP = (
    "Closing the fork's pull request, or a push to it, does not restore that review check: it "
    "stays the fork's skipped one, which the replies check cannot tell. Before merging, push a "
    "commit to the pull request from this repository, or re-run its own review job from the "
    "Actions tab; a replies-only run, /answerable recheck and /answerable review (which takes "
    "the newest review check on the commit, the fork's) do not restore it."
)

# Why a fork's replies check fails while a pull request from this repository
# is open at its head commit (PRReviewer._same_head_origins).
_DISPLACED_HELP = (
    "This pull request comes from a fork, and pull requests from this repository are open at "
    "its head commit: {numbers}. A check belongs to a commit and branch protection reads only "
    "the newest run of a workflow on it, so a review job skipped for the fork would pass their "
    "review check. This check, which is theirs too, fails while they are open at this commit. "
    + _RESTORE_REVIEW_HELP
)

# Why the replies check of a pull request from this repository fails while a
# fork's is open at its head commit (PRReviewer._same_head_origins). The guard
# reads only origins, so a fork's pull request whose workflow never ran here
# counts too, and anyone who can open a pull request can open one.
_FORKS_HELP = (
    "This pull request comes from this repository, and pull requests from forks are open at "
    "its head commit: {numbers}. A check belongs to a commit and branch protection reads only "
    "the newest run of a workflow on it, so a review job skipped for a fork would pass this "
    "pull request's review check. This check fails while they are open at this commit. "
    "Anyone who can open a pull request, with no rights in this repository, can open one from "
    "a fork at this commit, and it counts whether or not its workflow ran at this commit: "
    "close it (block the user if it happens again), then re-run this pull request's replies "
    "job, or push a commit to it. Where a fork's workflow did run here, its skipped review may "
    "be this commit's review check. "
    + _RESTORE_REVIEW_HELP
)


def _items(value: object, kind: type) -> list[Any]:
    """The entries of *value* that are *kind*, or ``[]`` when it is no list."""
    if not isinstance(value, list):
        return []
    return [v for v in value if isinstance(v, kind) and not isinstance(v, bool)]


def _note_non_blocking(unreplied_report: Any, log: logging.Logger, report: RunReport) -> int:
    """List the unanswered findings that do not block; return how many there are."""
    threads = _items(getattr(unreplied_report, "non_blocking_inline", []), ReviewThread)
    overflow = _items(getattr(unreplied_report, "non_blocking_overflow", []), OverflowFinding)
    for thread in threads:
        title = _extract_thread_title(thread.body or "") or "(untitled)"
        log.info("Unanswered, not blocking: %s — %s", thread.path, title)
        report.non_blocking_items.append(ReportItem(
            label="inline",
            location=f"{thread.path}:{thread.line}" if thread.line else str(thread.path),
            title=title,
        ))
    for finding in overflow:
        handle = _answer_handle(finding)
        log.info("Unanswered, not blocking: %s %s:%d", handle, finding.file, finding.line)
        report.non_blocking_items.append(ReportItem(
            label="overflow",
            location=f"{finding.file}:{finding.line}",
            title=f"{handle} {finding.title}",
        ))
    return len(threads) + len(overflow)


def _note_other_marker_writers(unreplied_report: Any, log: logging.Logger, report: RunReport) -> None:
    """Warn once when blocking findings carry markers another account wrote
    (:meth:`answerable.review.PRReviewer._other_marker_writers`)."""
    writers = [w for w in _items(getattr(unreplied_report, "other_marker_writers", []), str) if w]
    reviewer = getattr(unreplied_report, "reviewer_login", "")
    if not writers or not isinstance(reviewer, str) or not reviewer:
        return

    def say(name: Callable[[str], str]) -> str:
        return (
            f"Findings on this pull request were posted by {', '.join(name(w) for w in writers)}, "
            f"but this job's token belongs to {name(reviewer)}. Answerable reads a finding's "
            "severity and pre-existing mark only from markers its own account wrote, so each "
            "of these findings blocks at every fail-on. If the review job passes its own "
            f"{name('github-token')}, pass the same one to this job."
        )

    message = say(str)
    log.warning("%s", safe_log(message))
    report.annotate("warning", "reviewer-account", message, note=say(md_code))


def _answer_handle(finding: OverflowFinding) -> str:
    """The handle to list to answer an overflow *finding* the audit reported."""
    handle = getattr(finding, "answer_handle", "")
    return handle if isinstance(handle, str) and handle else finding.fingerprint



# ---------------------------------------------------------------------------
# merge_group runs (answerable.events)
# ---------------------------------------------------------------------------


def _merge_group_pr(args: argparse.Namespace, log: logging.Logger, report: RunReport) -> int:
    """The pull request a ``merge_group`` run is for, from its merge queue branch.

    Read from the payload's ``merge_group.head_ref`` and ``GITHUB_REF``; both
    that are there must name it, and ``--pr``, when given, must agree.
    Anything else ends the run (exit 1): which pull request to gate on
    cannot be told.
    """
    try:
        number = events.merge_queue_pr(events.merge_group_refs())
    except events.EventError as exc:
        log.error("merge_group event: %s", safe_log(str(exc)))
        number = None
    if number is None or (args.pr is not None and args.pr != number):
        message = (
            "merge_group event: could not tell which pull request the merge queue "
            "branch is for (gh-readonly-queue/<base>/pr-<number>-<sha>), or it is not "
            "the pr-number given, so the run stops."
        )
        log.error("%s", message)
        report.annotate("error", "merge-group", message)
        _fail(report, "MergeGroupError")
    report.pr = number
    return number


# ---------------------------------------------------------------------------
# Comment commands (answerable.commands)
# ---------------------------------------------------------------------------


def _command_host(repo: str, timeout: int, host: str | None = None) -> GitHubClient:
    """The client a comment command reads and writes through."""
    return GitHubClient(repo, timeout=timeout, host=host)


def _run_command(
    args: argparse.Namespace, settings: Settings, log: logging.Logger, report: RunReport,
) -> None:
    """Run the comment command of an ``issue_comment`` event (exit 0 unless it failed)."""
    if os.environ.get("GITHUB_EVENT_NAME") != "issue_comment":
        message = "mode command runs on issue_comment events only, so the run stops."
        log.error("%s", message)
        report.annotate("error", "command", message)
        _fail(report, "CommandError")
    try:
        event = commands.load_event(os.environ.get("GITHUB_EVENT_PATH"))
    except commands.CommandError as exc:
        log.error("Could not read the comment: %s", safe_log(str(exc)))
        report.annotate("error", "command", "Could not read the comment from the event payload.")
        _fail(report, "CommandError")
    if (event.repo and event.repo.lower() != args.repo.lower()) or (
        args.pr is not None and args.pr != event.number
    ):
        message = "The comment is not on the repository or pull request given, so the run stops."
        log.error("%s", message)
        report.annotate("error", "command", message)
        _fail(report, "CommandError")
    report.pr = event.number
    command = (
        commands.parse_command(event.body)
        if event.action == "created" and event.is_pull_request else None
    )
    if command is None:
        report.command_result = "ignored"
        log.info("The comment is not a new /answerable command on a pull request; nothing to do")
        _exit(report, decide_exit(ExitInputs(mode="command")), always=False)
        return
    report.command = command
    host = _command_host(
        args.repo, settings.get_int("gh_timeout"), settings.get_str("github_host") or None,
    )
    outcome = commands.run_command(
        host, event, command, {
            "review": settings.get_str("review_check_name"),
            "recheck": settings.get_str("replies_check_name"),
        },
    )
    report.command_result = outcome.result
    note = _COMMAND_NOTES.get(outcome.result)
    if note is not None:
        kind, text = note
        report.annotate(kind, "command", text.format(command=command, pr=event.number))
    if outcome.error is not None:
        report.failure_reason = outcome.error
    _exit(report, decide_exit(ExitInputs(mode="command", error=outcome.error)), always=False)


# What a command run says about how it ended (kind, message).
_COMMAND_NOTES: dict[str, tuple[Any, str]] = {
    "fork": ("notice", "PR #{pr} is from a fork; comment commands do not run on it."),
    "no-check": (
        "notice",
        "/answerable {command}: the head commit has no check of that name from GitHub "
        "Actions, so nothing was re-run. See review-check-name and replies-check-name.",
    ),
    "skipped": ("notice", "/answerable {command}: the check was skipped, so it was not re-run."),
    "head-moved": (
        "notice", "/answerable {command}: PR #{pr} moved while waiting; its new head has its own checks.",
    ),
    "timeout": (
        "error",
        "/answerable {command}: the check's workflow run did not finish in time; re-run it by hand.",
    ),
    "error": ("error", "/answerable {command} failed; see the log."),
}


# ---------------------------------------------------------------------------
# Local review (answerable.local)
# ---------------------------------------------------------------------------


def _main_local(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """``answerable --local``: review the local repository's diff, post nothing."""
    for flag, given in (("--repo", bool(args.repo)), ("--pr", args.pr is not None),
                        ("--mode", args.mode is not None), ("--dry-run", args.dry_run)):
        if given:
            parser.error(f"--local reviews the local repository; {flag} does not apply")
    cli_values, problems = settings_mod.values_from_args(args)
    if problems:
        parser.error("; ".join(problems))
    _configure_logging()
    log = logging.getLogger("answerable.cli")
    # The run moves to the top of the repository below; a relative settings
    # file or run record names a path where the command ran, as in every mode.
    if args.run_record:
        args.run_record = os.path.abspath(args.run_record)
    explicit = os.environ.get(CONFIG_ENV_VAR)
    if explicit:
        os.environ[CONFIG_ENV_VAR] = os.path.abspath(explicit)
    report = RunReport(
        repo="", pr=None, version=__version__, mode="local", run_record_path=args.run_record,
    )
    report.job_summary = False
    code: object = None
    try:
        try:
            root = local.repo_root(Path.cwd())
        except local.LocalError as exc:
            log.error("--local needs a git repository: %s", safe_log(str(exc)))
            _fail(report, "LocalError")
        # The sessions read the repository from its top.
        os.chdir(root)
        settings = _resolve_local_settings(cli_values, log, report)
        _forget_secrets()
        report.provider = settings.get_str("provider")
        _check_session_setup(settings, log, report)
        dirs = _resolve_local_context_dirs(settings, log, report)
        _check_credentials(settings, log, report, dirs)
        _check_exports(settings, log, report, dirs, run_record=args.run_record)
        try:
            diff = local.local_diff(root, base=args.base, uncommitted=args.uncommitted)
        except local.LocalError as exc:
            log.error("Could not read the local diff: %s", safe_log(str(exc)))
            _fail(report, "LocalError")
        report.reviewed_sha = diff.head
        files = local.GitFiles(root, diff.head)
        gitattributes = _local_gitattributes(files, diff.head, settings, log)
        context = _local_context(files, diff.head, settings, log, report, dirs)
        body = "\n".join(f"- {subject}" for subject in diff.subjects)
        reviewer = PRReviewer(
            github_repo="local/repository",
            settings=settings,
            code_host=cast(CodeHost, local.LocalHost(diff.title, body)),
            gitattributes=gitattributes,
            context=context,
            transcripts=_transcript_log(report),
        )
        report.stats = reviewer.stats
        log.info("Reviewing %s", safe_log(diff.title))
        try:
            result = asyncio.run(reviewer.review_local(diff.text, listed=diff.coverage))
        except SessionCapError as exc:
            _fail_cap(exc, log, report)
        except Exception as exc:
            log.exception("Review failed")
            _fail(report, type(exc).__name__)
        _finish_local(args, diff, result, log, report, settings)
    except SystemExit as exc:
        code = exc.code
        raise
    except BaseException as exc:
        code = 1
        report.failure_reason = type(exc).__name__
        raise
    finally:
        report.finish(code)
        _write_exports(report, log)
        if args.run_record:
            report.write_run_record(args.run_record, log)


def _resolve_local_settings(
    cli_values: Mapping[str, Any], log: logging.Logger, report: RunReport,
) -> Settings:
    """Settings for a local review: the local settings file, the environment
    and the flags (a setting a file may not set stays out, as always).

    Dedupe, the fix check and linked issues read the pull request, so they
    are off.
    """
    load = report.config
    settings = settings_mod.resolve([("config", _load_review_defaults(load)), ("cli", cli_values)])
    if settings.get_str("config_source") == "default-branch":
        log.warning("config-source default-branch is ignored with --local; the local file is read")
    if load.ignored:
        log.warning("Some settings were ignored: %s", ", ".join(load.ignored))
    if load.deprecated:
        log.warning("%s", _DEPRECATED_SETTINGS + ", ".join(load.deprecated))
    return settings.replace(
        dedupe_findings=False, resolve_fixed_threads=False, linked_issues="off",
    )


def _resolve_local_context_dirs(
    settings: Settings, log: logging.Logger, report: RunReport,
) -> list[Path]:
    """The checked ``context_paths`` for a local review; one that may not be
    read ends the run (exit 1), as in the action."""
    values = settings.get_list("context_paths")
    if not values:
        return []
    try:
        dirs = resolve_context_dirs(values, cwd=_session_root())
    except ContextPathError as exc:
        log.error("%s", safe_log(f"context-paths cannot be used: {exc}. The run stops."))
        _fail(report, "context_paths")
    report.context_dirs = len(dirs)
    return dirs


def _local_gitattributes(
    files: local.GitFiles, head: str, settings: Settings, log: logging.Logger,
) -> GitAttributes | None:
    """``HEAD``'s root ``.gitattributes``, for ``gitattributes_filter = "generated"``."""
    if settings.get_str("gitattributes_filter") != "generated":
        return None
    try:
        text = files.get_file_text(".gitattributes", head, max_bytes=MAX_GITATTRIBUTES_BYTES)
    except local.LocalError as exc:
        log.warning("Could not read .gitattributes at HEAD, so no file is left out: %s",
                    safe_log(str(exc)))
        return None
    return GitAttributes.parse(text) if text is not None else None


def _local_context(
    files: local.GitFiles, head: str, settings: Settings, log: logging.Logger,
    report: RunReport, dirs: list[Path],
) -> ReviewContext:
    """The trusted instructions of a local review, read from ``HEAD`` with the
    default file names; one that cannot be read ends the run (exit 1), except
    that one with the default name that is too large or not text is left out
    with a warning."""
    context_files = None
    if files_wanted(settings, default_branch=True):
        try:
            context_files = fetch_context_files(files, head, settings, default_branch=True)
        except TrustedFileError as exc:
            log.error("Could not read %s at HEAD: %s", safe_log(exc.path), safe_log(str(exc.cause)))
            _fail(report, "trusted_files")
        if context_files.unused:
            log.warning(
                "Some instruction files at HEAD were not used, as they are over 20 KB "
                "or not text: %s", ", ".join(context_files.unused),
            )
    context = ReviewContext.from_settings(settings, context_files, [str(d) for d in dirs])
    report.instructions = context.sources()
    return context


def _finish_local(
    args: argparse.Namespace, diff: local.LocalDiff, result: Any, log: logging.Logger,
    report: RunReport, settings: Settings,
) -> None:
    """Print a local review (text, or JSON with ``--json``) and exit as
    ``fail-on`` and the noise settings say."""
    noise = NoisePolicy.from_settings(settings)
    findings, capped = noise.cap(list(result.findings))
    if report.exports is not None and report.exports.wants_findings:
        report.ledger = FindingsLedger.of_review(result)
        report.ledger.settle(posted=findings, capped=capped)
    blocking = _blocking(settings, findings, [])
    blocking_ids = {id(f) for f in blocking}
    report.findings = len(result.findings)
    report.posted = 0
    report.blocking = len(blocking)
    _note_coverage(result, log, report)
    _note_incomplete(result, log, report)
    _note_capped(capped, log, report)
    inputs = _exit_inputs(
        "local", settings, report, result, unusable=bool(result.unusable),
        blocking_posted=len(blocking),
    )
    decision = decide_exit(inputs)
    _note_failure(report, inputs, decision)
    if args.json:
        print(safe_json(json.dumps(_local_json(diff, result, findings, blocking_ids, capped, decision), indent=2)))
    else:
        _say(f"Summary: {result.summary}")
        _say_coverage(getattr(result, "coverage", None))
        _say(f"Findings: {len(findings)} ({len(blocking)} blocking)")
        for f in findings:
            mark = " [blocking]" if id(f) in blocking_ids else ""
            _say(f"  [{f.severity}]{mark} {f.file}:{f.line} — {f.title}")
            for line in (f.description, f.fix_plan):
                if line:
                    _say(f"      {line}")
        held = [*_suppressed(result), *((f, CAPPED_REASON) for f in capped)]
        if held:
            _say(f"Not shown by the noise settings: {len(held)}")
        if result.refuted:
            _say(f"Refuted by verification: {len(result.refuted)}")
    _exit(report, decision, always=True)


def _local_json(
    diff: local.LocalDiff, result: Any, findings: list[Any], blocking_ids: set[int],
    capped: list[Any], decision: ExitDecision,
) -> dict[str, Any]:
    """The ``--json`` output of a local review: version 1."""
    def text(value: object) -> str:
        return scrub_secrets(html.unescape(value)) if isinstance(value, str) else ""

    return {
        "version": 1,
        "base": diff.base,
        "merge_base": diff.merge_base,
        "head": diff.head,
        "uncommitted": diff.uncommitted,
        "summary": text(result.summary),
        "findings": [
            {
                "file": text(f.file), "line": f.line, "severity": f.severity,
                "category": text(getattr(f, "category", "")),
                "confidence": getattr(f, "confidence", None),
                "pre_existing": getattr(f, "pre_existing", False) is True,
                "blocking": id(f) in blocking_ids,
                "title": text(f.title), "description": text(f.description),
                "fix_plan": text(f.fix_plan), "suggested_code": text(f.suggested_code),
            }
            for f in findings
        ],
        "not_shown": len(_suppressed(result)) + len(capped),
        "refuted": len(result.refuted),
        "complete": getattr(result, "complete", False) is True,
        "result": str(decision.result),
        "exit_code": decision.code,
    }


if __name__ == "__main__":
    main()
