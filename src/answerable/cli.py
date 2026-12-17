#!/usr/bin/env python3
"""CLI entry point for AI code review of pull requests.

Usage:
    answerable --repo owner/repo --pr 42 [--dry-run]
    answerable --repo owner/repo --pr 42 --require-comment-replies
    answerable --repo owner/repo --pr 42 --skip-verification
    answerable --repo owner/repo --pr 42 --skip-dedupe
    answerable --repo owner/repo --pr 42 --skip-resolve-fixed

Findings are adversarially verified before posting: a second agent session,
fresh and sharing none of the reviewer's context, tries to disprove each one,
and findings it refutes are dropped. ``--skip-verification`` posts the
reviewer's findings unverified.

A further fresh session then compares the surviving findings with feedback
already on the PR — review threads, review summaries, and conversation comments
from humans, other agents, or earlier runs — and drops any that repeat it. A
bug that repeats a *resolved* thread is still broken, so that thread gets a
reply saying the defect persists and is unresolved instead.
``--skip-dedupe`` turns that pass off.

Another fresh session checks the reviewer's open review threads against the
current code. Threads whose defect is gone are resolved, with a reply saying
why; threads this run's findings match again are never resolved as fixed. When unsure,
the thread stays open. It also checks the reason of a "disputed: <reason>" answer:
the thread is resolved if the reason holds, and gets a reply, after which it needs
another answer, if the code contradicts it. ``--skip-resolve-fixed`` turns that
pass off.

Exits 1 whenever the reviewer produces a comment — i.e. a finding of any
severity (bug, suggestion, or nit) is newly posted, or a bug is flagged as
persisting on a resolved thread. A finding is not posted when an open issue
labelled ``ai-review`` names its file and has the same title. When the last
reply on an open thread contains "Could not prove this defect" (or "bug") and a
later review finds it again under the same title, it becomes such an issue
instead. Findings held back by an issue, escalated to one, or matching an existing review thread are not freshly produced and do not
affect the exit code, and neither do threads resolved as fixed. Infrastructure failures (API errors, SDK crashes) also
exit 1 so CI surfaces broken review runs, and so do a session calling a tool it
was not given (a few refused calls to ``StructuredOutput`` aside) and an answer from Claude that is unusable twice in a row.

With ``--require-comment-replies`` the diff review and posting are skipped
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

``--run-record PATH`` writes a small JSON summary of the run to PATH.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import sys
import time
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from answerable import __version__
from answerable.markers import _ALL_COMMENT_TERMINAL_MARKERS
from answerable.review import (
    _OVERFLOW_ACK_SENTINEL,
    ACK_FIX_HELD_BACK,
    ACK_IN_REVIEW,
    ACK_NO_WRITE,
    ACK_NOT_FIRST,
    ACK_PASTED_FINDING,
    ACK_WITHOUT_MARKER,
    ACK_WITHOUT_VERDICT,
    PRReviewer,
    UnrepliedComments,
    _extract_thread_title,
)
from answerable.shard import Unreviewed, unreviewed_note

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
}

# What the gate says about a thread it counts as unanswered, after the reason.
_INLINE_ANSWER_HELP = (
    "Someone with write access has to {resolve}post a new reply that starts with one of: "
    "fixed in <commit>, disputed: <reason>, tracked in #<issue>."
)

# GitHub shows about ten error annotations per step and drops the rest.
_MAX_ANNOTATIONS = 10

# ---------------------------------------------------------------------------
# Config defaults — optionally loaded from a TOML [review] section and/or
# ANSWERABLE_* environment variables. CLI arguments always win.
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


def _annotate(level: str, message: str) -> None:
    """Print *message* as a GitHub Actions annotation; do nothing elsewhere.

    *message* may quote the pull request, so it is encoded as a workflow
    command's data must be, or a line break in it could start another command.
    ASCII only, because stdout is not UTF-8 on every runner.
    """
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    data = message.encode("ascii", "backslashreplace").decode("ascii")
    data = data.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    print(f"::{level} title=Answerable::{data}", flush=True)


def _one_line(text: str, limit: int) -> str:
    """Return *text*, which the pull request may have chosen, safe for a log line.

    One line of at most *limit* printable characters, without the ``##[`` that
    the Actions runner reads as a workflow command anywhere in a line.
    """
    text = " ".join(text.split()).replace("##[", "##?")
    return "".join(c if c.isprintable() else "?" for c in text)[:limit]


def _report_unanswered(report: UnrepliedComments, log: logging.Logger) -> None:
    """Say, for each unanswered finding, why, and which words would answer it."""
    messages: list[str] = []
    for thread in report.inline:
        title = _one_line(_extract_thread_title(thread.body or "") or "(untitled)", 120)
        where = _one_line(f"{thread.path}:{thread.line}" if thread.line else thread.path, 200)
        why = report.inline_notes.get(thread.thread_id, "")
        how = _INLINE_ANSWER_HELP.format(resolve="" if thread.is_resolved else "resolve the thread, or ")
        messages.append(f'Unanswered: {where} "{title}". {why} {how}')
    for finding in report.overflow:
        title = _one_line(finding.title, 120)
        where = _one_line(f"{finding.file}:{finding.line}", 200)
        note = _OVERFLOW_ACK_NOTES.get(
            report.overflow_notes.get(finding.fingerprint, ""),
            "No PR comment acknowledges this handle",
        )
        messages.append(f'Unanswered: {finding.fingerprint} {where} "{title}": {note}.')
    for message in messages:
        log.error("%s", message)

    room = _MAX_ANNOTATIONS
    if report.overflow:
        # An overflow finding has no thread, so nothing on the PR shows what an
        # answer looks like.
        log.error("%s", _OVERFLOW_ANSWER_HELP)
        _annotate("error", _OVERFLOW_ANSWER_HELP)
        room -= 1
    shown = messages if len(messages) <= room else messages[: room - 1]
    for message in shown:
        _annotate("error", message)
    if len(messages) > len(shown):
        _annotate("error", f"{len(messages) - len(shown)} more unanswered finding(s): see the log.")


def _report_unreviewed(unreviewed: Unreviewed, log: logging.Logger) -> None:
    """Name the files the size limits kept from a full review.

    A run that finds nothing posts nothing, so this is the only sign that such
    a pull request wasn't read in full.
    """
    note = unreviewed_note(unreviewed)
    if not note:
        return
    log.warning("%s", unreviewed_note(unreviewed, cap=None))
    _annotate("warning", note)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        try:
            with open(summary, "a", encoding="utf-8") as file:
                file.write(f"**Answerable:** {note}\n\n")
        except OSError:
            log.warning("Could not write the job summary", exc_info=True)


def _log_ignored_files(log: logging.Logger) -> None:
    """Say which files in the checkout look like reviewer setup but aren't used."""
    cwd = Path.cwd()
    if (
        _ignore_repo_config()
        and not os.environ.get(CONFIG_ENV_VAR)
        and (cwd / "answerable.toml").is_file()
    ):
        message = (
            "answerable.toml in the checkout is ignored, because the pull request "
            "can change it. Use the action's inputs instead."
        )
        log.warning("%s", message)
        _annotate("warning", message)
    if any((cwd / name).is_file() for name in ("CLAUDE.md", ".claude/CLAUDE.md")):
        log.info("CLAUDE.md is not loaded as instructions; the reviewer can only read it as a file")


def _load_toml_defaults() -> dict[str, int]:
    """Load the [review] section from the first config file that has one."""
    for candidate in _config_candidates():
        if candidate.is_file():
            try:
                data = tomllib.loads(candidate.read_text(encoding="utf-8"))
                section = data.get("review", {})
                if isinstance(section, dict) and section:
                    result: dict[str, int] = {}
                    for key, default in _CONFIG_KEYS.items():
                        with contextlib.suppress(TypeError, ValueError):
                            result[key] = int(section.get(key, default))
                    return result
            except Exception:
                pass
    return {}


def _load_env_overrides() -> dict[str, int]:
    """Read ANSWERABLE_<KEY> integer overrides from the environment."""
    result: dict[str, int] = {}
    for key in _CONFIG_KEYS:
        raw = os.environ.get(_ENV_PREFIX + key.upper())
        if raw is None or not raw.strip():
            continue
        with contextlib.suppress(ValueError):
            result[key] = int(raw.strip())
    return result


def _load_review_defaults() -> dict[str, int]:
    """Merge config-file defaults with environment overrides (env wins)."""
    result = _load_toml_defaults()
    result.update(_load_env_overrides())
    return result


def main() -> None:
    toml_defaults = _load_review_defaults()

    parser = argparse.ArgumentParser(description="AI code review for PRs")
    parser.add_argument("--repo", required=True, help="GitHub repo (owner/repo)")
    parser.add_argument("--pr", required=True, type=int, help="PR number")
    parser.add_argument(
        "--max-diff-chars", type=int,
        default=toml_defaults.get("max_diff_chars", _DEFAULT_MAX_DIFF_CHARS),
    )
    parser.add_argument(
        "--max-files", type=int,
        default=toml_defaults.get("max_files", _DEFAULT_MAX_FILES),
    )
    parser.add_argument(
        "--max-shards", type=int,
        default=toml_defaults.get("max_shards", _DEFAULT_MAX_SHARDS),
        help=(
            "Review a diff too large for one review in up to this many parts, "
            "each within --max-diff-chars/--max-files, instead of dropping "
            "its largest files (1 = off)"
        ),
    )
    parser.add_argument(
        "--gh-timeout", type=int,
        default=toml_defaults.get("gh_timeout", _DEFAULT_GH_TIMEOUT),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print review to stdout instead of posting",
    )
    parser.add_argument(
        "--require-comment-replies",
        action="store_true",
        default=bool(toml_defaults.get(
            "require_comment_replies", _DEFAULT_REQUIRE_COMMENT_REPLIES,
        )),
        help=(
            "Check-only: skip the diff review and exit 1 if any of the "
            "reviewer's own findings (inline or overflow) lack an answer"
        ),
    )
    parser.add_argument(
        "--trusted-bots", metavar="LOGINS", default="",
        help=(
            "Comma-separated bot logins whose answers count, such as "
            "my-app[bot] (default: none; only people with write access)"
        ),
    )
    parser.add_argument(
        "--skip-verification",
        action="store_true",
        default=not toml_defaults.get(
            "verify_findings", _DEFAULT_VERIFY_FINDINGS,
        ),
        help=(
            "Post the reviewer's findings without the adversarial "
            "verification pass that drops findings a fresh session refutes"
        ),
    )
    parser.add_argument(
        "--skip-dedupe",
        action="store_true",
        default=not toml_defaults.get(
            "dedupe_findings", _DEFAULT_DEDUPE_FINDINGS,
        ),
        help=(
            "Skip the session that drops findings repeating feedback already "
            "on the PR (from humans, other agents, or earlier reviews)"
        ),
    )
    parser.add_argument(
        "--skip-resolve-fixed",
        action="store_true",
        default=not toml_defaults.get(
            "resolve_fixed_threads", _DEFAULT_RESOLVE_FIXED_THREADS,
        ),
        help=(
            "Skip the session that resolves the reviewer's open threads whose "
            "defect is no longer in the current code, and checks disputes"
        ),
    )
    parser.add_argument(
        "--run-record", metavar="PATH",
        help=(
            "Write a JSON summary of the run (outcome, session and tool "
            "counts, cost; no code or finding text) to PATH"
        ),
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    log = logging.getLogger("answerable.cli")
    _log_ignored_files(log)

    reviewer = PRReviewer(
        github_repo=args.repo,
        max_diff_chars=args.max_diff_chars,
        max_files=args.max_files,
        max_shards=args.max_shards,
        gh_timeout=args.gh_timeout,
        verify_findings=not args.skip_verification,
        dedupe_findings=not args.skip_dedupe,
        resolve_fixed=not args.skip_resolve_fixed,
        trusted_bots=args.trusted_bots,
    )

    # _run fills in the failure reason and the counts as it goes.
    record: dict[str, Any] = {
        "failure_reason": None, "unusable_passes": None, "findings": None,
        "files_left_out": None, "files_cut_short": None,
    }
    started = time.time()
    code: object = None
    try:
        _run(args, reviewer, log, record)
    except SystemExit as exc:
        code = exc.code
        raise
    except BaseException as exc:
        code = 1
        record["failure_reason"] = type(exc).__name__
        raise
    finally:
        if args.run_record:
            _write_run_record(args, reviewer, log, record, started, failed=bool(code))


def _write_run_record(
    args: argparse.Namespace,
    reviewer: PRReviewer,
    log: logging.Logger,
    record: dict[str, Any],
    started: float,
    *,
    failed: bool,
) -> None:
    """Write the run record. A failure is logged and never changes the result.

    Holds counts, names and fixed words only: an exception contributes its
    class name, not its message, which can quote code or a response.
    """
    try:
        mode = "replies" if args.require_comment_replies else "dry-run" if args.dry_run else "review"
        stats = reviewer.stats
        path = Path(args.run_record)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "time": datetime.fromtimestamp(started, UTC).isoformat(timespec="seconds"),
            "repo": args.repo,
            "pr": args.pr,
            "mode": mode,
            "version": __version__,
            "outcome": "failed" if failed else "passed",
            "failure_reason": record["failure_reason"],
            "unusable_passes": record["unusable_passes"],
            "sessions": stats.sessions,
            "tool_counts": dict(stats.tool_counts),
            "findings": record["findings"],
            "files_left_out": record["files_left_out"],
            "files_cut_short": record["files_cut_short"],
            "duration_seconds": round(time.time() - started, 1),
            "estimated_cost_usd": stats.cost_usd,
        }, indent=2) + "\n", encoding="utf-8")
    except Exception:
        log.warning("Could not write the run record", exc_info=True)


def _run(
    args: argparse.Namespace,
    reviewer: PRReviewer,
    log: logging.Logger,
    record: dict[str, Any],
) -> None:
    """Run the selected mode, exiting 1 on failure and noting why in *record*."""
    if args.require_comment_replies:
        # Check-only mode: skip the diff review and posting entirely. This is a
        # read-only audit of reply state — it makes no model call and posts
        # nothing, so reviewer.review / asyncio.run never run.
        try:
            report = reviewer.find_unreplied_comments(args.pr)
        except Exception as exc:
            record["failure_reason"] = type(exc).__name__
            log.exception("Reply-coverage check failed")
            why = (str(exc) or repr(exc)).splitlines()[0]
            _annotate("error", f"Reply-coverage check failed: {why}")
            sys.exit(1)  # infrastructure failure — surface in CI

        _report_unanswered(report, log)
        unanswered = len(report.inline) + len(report.overflow)
        record["findings"] = unanswered
        if unanswered:
            record["failure_reason"] = "unanswered_findings"
            log.error(
                "Failing check: %d unanswered finding(s) on PR #%d",
                unanswered, args.pr,
            )
            sys.exit(1)
        log.info("No unanswered findings on PR #%d", args.pr)
        sys.exit(0)

    try:
        result = asyncio.run(reviewer.review(args.pr))
    except Exception as exc:
        record["failure_reason"] = type(exc).__name__
        log.exception("Review failed")
        sys.exit(1)

    record["findings"] = len(result.findings) + len(result.persisting)
    record["unusable_passes"] = result.unusable
    record["files_left_out"] = len(result.unreviewed.omitted)
    record["files_cut_short"] = len(result.unreviewed.cut)
    _report_unreviewed(result.unreviewed, log)
    if result.unusable:
        # Set first, so posted findings or a posting failure override it.
        record["failure_reason"] = "unusable_answer"
        log.error(
            "Failing review: Claude's answer was unusable twice in: %s",
            ", ".join(result.unusable),
        )

    if result.refuted or result.revised:
        log.info(
            "Adversarial verification dropped %d and revised %d of %d finding(s)",
            len(result.refuted), len(result.revised),
            len(result.refuted) + len(result.findings) + len(result.duplicates)
            + len(result.persisting),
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
    if result.fixed:
        log.info(
            "Fix check found %d open thread(s) fixed in the current code or rightly disputed",
            len(result.fixed),
        )
    if result.rejected:
        log.info("Fix check found %d dispute(s) that the code contradicts", len(result.rejected))

    if args.dry_run:
        # Apply the same filtering as the real run so the exit code matches.
        # _categorize_by_thread_state skips findings with existing unresolved
        # review threads (it needs all of them, to match each thread to one);
        # _filter_tracked_findings removes the ones already tracked by open
        # GitHub issues.  Any finding that survives both filters (i.e. would
        # actually be posted or cause a reopen) triggers exit 1, regardless of
        # severity.
        # Bugs the dedupe matched to a resolved thread would get a reply and
        # reopen it, so they count too unless an open issue tracks them.
        persisting = [p.finding for p in result.persisting]
        try:
            actioned = []
            if result.findings:
                new_findings, _skip, reopen = reviewer._categorize_by_thread_state(
                    args.pr, result.findings,
                )
                actioned = new_findings + [f for f, _ in reopen]
            if actioned:
                actioned = reviewer._filter_tracked_findings(actioned)
            if persisting:
                actioned += reviewer._filter_tracked_findings(persisting)
        except Exception:
            log.exception("Dry-run filtering failed; falling back to raw findings")
            actioned = [*result.findings, *persisting]
        has_findings = bool(actioned)

        print(f"Summary: {result.summary}")
        print(f"Findings: {len(result.findings)}")
        for f in result.findings:
            print(f"  [{f.severity}] {f.file}:{f.line} — {f.title}")
        if result.refuted:
            print(f"Refuted by verification: {len(result.refuted)}")
            for r in result.refuted:
                f = r.finding
                print(f"  [{f.severity}] {f.file}:{f.line} — {f.title}: {r.reason}")
        if result.revised:
            print(f"Revised by verification: {len(result.revised)}")
            for rv in result.revised:
                o, n = rv.original, rv.revised
                print(
                    f"  [{o.severity}] {o.file}:{o.line} — {o.title} → "
                    f"[{n.severity}] {n.file}:{n.line} — {n.title}: {rv.reason}"
                )
        if result.persisting:
            print(f"Still broken on resolved threads (would reopen): {len(result.persisting)}")
            for pf in result.persisting:
                f = pf.finding
                print(
                    f"  [{f.severity}] {f.file}:{f.line} — {f.title} "
                    f"(reopens {pf.existing}): {pf.reason}"
                )
        if result.duplicates:
            print(f"Already raised on the PR: {len(result.duplicates)}")
            for d in result.duplicates:
                f = d.finding
                print(
                    f"  [{f.severity}] {f.file}:{f.line} — {f.title} "
                    f"(repeats {d.existing}): {d.reason}"
                )
        # Settling a thread posts no finding, so it never fails the run.
        for heading, settled in (
            ("Fixed in the current code (would resolve)", [ft for ft in result.fixed if not ft.disputed]),
            ("Rightly disputed (would resolve)", [ft for ft in result.fixed if ft.disputed]),
            ("Wrongly disputed (would reply)", result.rejected),
        ):
            if settled:
                print(f"{heading}: {len(settled)}")
            for ft in settled:
                t = ft.thread
                where = f"{t.path}:{t.line}" if t.line else t.path
                title = _extract_thread_title(t.body or "") or "(untitled)"
                print(f"  {where} — {title}: {ft.reason}")
        if has_findings:
            record["failure_reason"] = "findings"
        sys.exit(1 if has_findings or result.unusable else 0)

    try:
        post_result = reviewer.post_review(
            args.pr, result.findings, result.summary,
            diff=result.diff or None,
            persisting=result.persisting,
            fixed=result.fixed,
            unreviewed=result.unreviewed,
            rejected=result.rejected,
        )
    except Exception as exc:
        record["failure_reason"] = type(exc).__name__
        log.exception("Failed to post review comment")
        # Print to CI log as fallback
        print(f"Summary: {result.summary}")
        for f in result.findings:
            print(f"  [{f.severity}] {f.file}:{f.line} — {f.title}: {f.description}")
        sys.exit(1)  # infrastructure failure — surface in CI

    actioned = post_result.posted + post_result.reopened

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
        _annotate("warning", message)

    if post_result.skipped:
        log.info(
            "Skipped %d finding(s) with existing review threads",
            len(post_result.skipped),
        )

    # Fail whenever the reviewer produced a comment: any finding of any
    # severity that was newly posted, or a bug flagged as persisting on a
    # resolved thread, must be addressed before the PR proceeds. Findings
    # already tracked by open issues (filtered), escalated to issues
    # (disputed), or matching an existing review thread (skipped) are not
    # freshly produced, so they do not block.
    if actioned:
        record["failure_reason"] = "findings"
        log.error(
            "Failing review: %d comment(s) posted on PR #%d",
            len(actioned), args.pr,
        )
        sys.exit(1)
    if result.unusable:
        sys.exit(1)


if __name__ == "__main__":
    main()
