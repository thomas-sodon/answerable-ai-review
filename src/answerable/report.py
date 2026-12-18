"""Everything a run reports about itself, written once when it ends.

:class:`RunReport` gathers counts and short lists as the run goes, then
writes them to up to three places:

- the run record (``--run-record PATH``): JSON with counts, names and fixed
  words only, never code, prompts, finding text or error messages;
- ``$GITHUB_OUTPUT``: one ``name=value`` line per action output, every
  value a single line;
- ``$GITHUB_STEP_SUMMARY`` (setting ``job_summary``): Markdown with the
  result, the counts, and the findings posted or unanswered.  Text that came
  from the pull request or from Claude (titles, file names) only ever
  appears inside code spans, flattened to one line, so it cannot add links,
  images, HTML or mentions.  The whole summary stays under
  :data:`SUMMARY_MAX_BYTES`.

Annotations go through :meth:`RunReport.annotate`, at most one per category
per run, escaped as the Actions toolkit does.  A failure to write any of
these is logged and never changes the run's result.
"""

from __future__ import annotations

import html
import json
import logging
import os
import re
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from answerable.config import ConfigLoad
from answerable.gate import Result
from answerable.noise import REASON_TEXT
from answerable.sanitize import escape_annotation
from answerable.sdk import RunStats, sdk_versions

if TYPE_CHECKING:
    from answerable.exports import ExportTargets
    from answerable.ledger import FindingsLedger
    from answerable.transcripts import TranscriptLog

logger = logging.getLogger("answerable")

# GitHub refuses a step summary over 1 MiB; leave room for anything else the
# job's other steps write.
SUMMARY_MAX_BYTES = 900 * 1024
# Items shown per list in the job summary; the rest are counted.
LIST_LIMIT = 50
# Characters of a title or path shown in the job summary.
TEXT_LIMIT = 200

AnnotationKind = Literal["notice", "warning", "error"]

_OUTPUT_NAME_RE = re.compile(r"[a-z][a-z0-9-]*")
_ASCII_PUNCTUATION = frozenset("!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~")

_HEADLINES: dict[str, str] = {
    Result.PASSED: "passed",
    Result.FAILED_FINDINGS: "failed: new findings",
    Result.FAILED_UNANSWERED: "failed: findings unanswered",
    Result.FAILED_ERROR: "failed: the run hit an error",
    Result.FAILED_INCOMPLETE: "failed: the review is incomplete",
    Result.OBSERVE_WOULD_FAIL: "passed (observe mode; would have failed)",
    Result.ERROR_ALLOWED: "passed with an allowed error: the review did not run",
    Result.CARRIED_FORWARD: "passed: verdict carried forward",
    Result.SKIPPED: "skipped",
    Result.WITHHELD: "failed: withheld for another PR on the same commit",
}


# What each error on-error: warn allows was, for the summary's banner.
_ALLOWED_ERROR_TEXT: dict[str, str] = {
    "anthropic": "Claude could not be reached: a credential, credit or quota error",
    "github": "GitHub failed while the pull request was read",
    "credential": "No Anthropic credential was given",
}


def _flatten(text: object) -> str:
    """*text* on one line: unprintable characters become spaces, runs collapse."""
    raw = text if isinstance(text, str) else str(text)
    return " ".join("".join(ch if ch.isprintable() else " " for ch in raw).split())


def md_code(text: object, limit: int = TEXT_LIMIT) -> str:
    """*text* as one Markdown code span, so nothing in it renders as markup.

    Flattened to one line and clipped to *limit* characters.  The fence is one
    backtick longer than the longest run inside, padded with spaces where a
    backtick would touch it.
    """
    flat = _flatten(text)
    if len(flat) > limit:
        flat = flat[: max(limit - 3, 0)].rstrip() + "..."
    if not flat:
        return "` `"
    longest = max((len(run) for run in re.findall(r"`+", flat)), default=0)
    fence = "`" * (longest + 1)
    if flat.startswith("`") or flat.endswith("`"):
        flat = f" {flat} "
    return f"{fence}{flat}{fence}"


def md_plain(text: object) -> str:
    """*text* as plain Markdown: one line, every ASCII punctuation mark escaped."""
    return "".join("\\" + ch if ch in _ASCII_PUNCTUATION else ch for ch in _flatten(text))


def _int_or_none(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


@dataclass(frozen=True)
class ReportItem:
    """One finding as the job summary lists it: a label, a place and a title."""

    label: str
    location: str
    title: str

    @classmethod
    def of_finding(cls, finding: object, label: str | None = None) -> ReportItem:
        """From a review finding (``severity``, ``file``, ``line``, ``title``).

        *label* is a fixed word shown in place of the severity.

        The title's entities, which cleaning wrote for posting, are decoded:
        it is shown only as inline code, where they would show as written.
        """
        line = _int_or_none(getattr(finding, "line", None))
        file = str(getattr(finding, "file", ""))
        return cls(
            label=label if label is not None else str(getattr(finding, "severity", "")),
            location=f"{file}:{line}" if line else file,
            title=html.unescape(str(getattr(finding, "title", ""))),
        )


@dataclass
class RunReport:
    """What a run did, for the run record, the action outputs and the job summary."""

    repo: str = ""
    pr: int | None = None
    version: str = ""
    mode: str = "review"
    started: float = field(default_factory=time.time)
    run_record_path: str | None = None
    job_summary: bool = True
    stats: RunStats | None = None
    config: ConfigLoad = field(default_factory=ConfigLoad)
    provider: str = "anthropic"
    # Set as the run goes; None = not reached or not measured.
    result: Result | None = None
    exit_code: int | None = None
    failure_reason: str | None = None
    findings: int | None = None
    posted: int | None = None
    blocking: int | None = None
    unanswered: int | None = None
    # Files the review could not read (size limits, no diff from GitHub),
    # files the scope rules left out, and files reviewed in part.
    omitted_files: int | None = None
    excluded_files: int | None = None
    truncated_files: int | None = None
    # Files not reviewed, counted by reason (answerable.scope.REASON_TEXT keys).
    not_reviewed: dict[str, int] = field(default_factory=dict)
    # (reason, path) of files not reviewed or reviewed in part, for the job summary.
    not_reviewed_items: list[tuple[str, str]] = field(default_factory=list)
    # Whether the review read every file it did not leave out (None: no review).
    coverage_complete: bool | None = None
    # The files the size limits left out or cut short (answerable.shard.Unreviewed),
    # and the passes whose answer from Claude was unusable twice (None: no review).
    files_left_out: int | None = None
    files_cut_short: int | None = None
    unusable_passes: list[str] | None = None
    reviewed_sha: str | None = None
    skipped_reason: str | None = None
    # Passes after the review that stopped at a session cap, and "dispute
    # check" when the fix check left a dispute out past the permission budget.
    incomplete: list[str] = field(default_factory=list)
    finished: float | None = None
    # Labelled counts for the summary table, in insertion order.
    counts: dict[str, int] = field(default_factory=dict)
    posted_items: list[ReportItem] = field(default_factory=list)
    posted_heading: str = "Posted findings"
    unanswered_items: list[ReportItem] = field(default_factory=list)
    # Unanswered findings that do not block (fail_on, pre-existing), and the
    # other open PRs at the same head commit with blocking unanswered ones.
    non_blocking_items: list[ReportItem] = field(default_factory=list)
    withheld_prs: list[int] = field(default_factory=list)
    # For a pull request from a fork, the open ones from this repository at
    # the same head commit, whose review check its skipped review would pass.
    displaced_prs: list[int] = field(default_factory=list)
    # For a pull request from this repository, the open ones from forks at
    # the same head commit, whose skipped review would pass its review check.
    fork_prs: list[int] = field(default_factory=list)
    # Which error on-error: warn allowed (answerable.onerror kinds, or
    # "credential"), when the run passed with one.
    error_allowed: str | None = None
    # Paths read from the default branch, which a PR's edits do not change.
    trusted_paths: list[str] = field(default_factory=list)
    # Fixed names of the trusted instructions the review had
    # (:meth:`~answerable.instructions.ReviewContext.sources`).
    instructions: list[str] = field(default_factory=list)
    # Refutations citing each exclusion or learning id.
    refuted_by_rule: dict[str, int] = field(default_factory=dict)
    # Findings the noise settings held back, counted by reason
    # (answerable.noise.REASON_TEXT keys), and new findings left out past
    # max-findings.  The items, labelled with the reason, are for the job summary.
    suppressed: dict[str, int] = field(default_factory=dict)
    capped: int = 0
    not_posted_items: list[ReportItem] = field(default_factory=list)
    # Blocking findings a posting step held back that the hold audit posted
    # (answerable.holds), counted by reason (answerable.holds.REASONS keys);
    # the items, labelled with the reason, are for the job summary.
    hold_audit: dict[str, int] = field(default_factory=dict)
    hold_audit_items: list[ReportItem] = field(default_factory=list)
    # Context directories given to the sessions, and linked issues read.
    context_dirs: int = 0
    linked_issues: int | None = None
    # The event that started the run (GITHUB_EVENT_NAME, when it looks like one).
    event: str | None = None
    # The review whose verdict was carried forward (answerable.carry).
    carried_forward_from: int | None = None
    # A comment command and how it ended (answerable.commands.RESULTS).
    command: str | None = None
    command_result: str | None = None
    # The run's checked export paths (answerable.exports), what became of
    # each finding when a findings or SARIF file is wanted (answerable.ledger),
    # and what was written.
    exports: ExportTargets | None = None
    ledger: FindingsLedger | None = None
    findings_file_path: str | None = None
    sarif_file_path: str | None = None
    transcripts: TranscriptLog | None = None
    notes: list[str] = field(default_factory=list)  # Markdown lines, already safe
    _annotated: set[str] = field(default_factory=set)

    # -- Gathering ----------------------------------------------------------

    def count(self, label: str, value: int) -> None:
        """Show *value* under *label* (a fixed phrase) in the summary table."""
        self.counts[label] = value

    def annotate(
        self, kind: AnnotationKind, category: str, message: str, *, note: str | None = None,
    ) -> bool:
        """Emit one annotation for *category* and note it in the job summary.

        Only the first call per category does anything, so a run never
        floods the annotation limit (10 per kind per step).  The annotation
        is printed only under GitHub Actions; *message* is escaped there.
        *note* is the summary's Markdown line (default: *message* as plain
        text).  Returns whether it emitted.
        """
        if category in self._annotated:
            return False
        self._annotated.add(category)
        self.notes.append(note if note is not None else md_plain(message))
        if os.environ.get("GITHUB_ACTIONS") == "true":
            print(f"::{kind} title=Answerable::{escape_annotation(message)}", flush=True)
        return True

    def finish(self, code: object) -> None:
        """Record how the run ended.  *code* is the exit code (``None`` = 0)."""
        self.finished = time.time()
        self.exit_code = code if isinstance(code, int) and not isinstance(code, bool) else (0 if code is None else 1)
        if self.result is None:
            self.result = Result.FAILED_ERROR if self.exit_code else Result.PASSED

    @property
    def outcome(self) -> str:
        return "failed" if self.exit_code else "passed"

    def _stats(self) -> RunStats:
        return self.stats if isinstance(self.stats, RunStats) else RunStats()

    def _cost(self) -> float | None:
        cost = self._stats().cost_usd
        return cost if isinstance(cost, int | float) and not isinstance(cost, bool) else None

    # -- Run record ---------------------------------------------------------

    def record(self) -> dict[str, Any]:
        """The run record: counts, names and fixed words only."""
        stats = self._stats()
        end = self.finished if self.finished is not None else time.time()
        versions = sdk_versions()
        return {
            "time": datetime.fromtimestamp(self.started, UTC).isoformat(timespec="seconds"),
            "repo": self.repo,
            "pr": self.pr,
            "mode": self.mode,
            "version": self.version,
            "outcome": self.outcome,
            "result": str(self.result) if self.result is not None else None,
            "failure_reason": self.failure_reason,
            "error_allowed": self.error_allowed,
            "sessions": stats.sessions,
            "tool_counts": dict(stats.tool_counts),
            "findings": self.findings,
            "posted": self.posted,
            "blocking": self.blocking,
            "unanswered": self.unanswered,
            "non_blocking_unanswered": len(self.non_blocking_items),
            "withheld": len(set(self.withheld_prs) | set(self.displaced_prs) | set(self.fork_prs)),
            "omitted_files": self.omitted_files,
            "excluded_files": self.excluded_files,
            "truncated_files": self.truncated_files,
            "not_reviewed": dict(self.not_reviewed),
            "coverage_complete": self.coverage_complete,
            "files_left_out": self.files_left_out,
            "files_cut_short": self.files_cut_short,
            "unusable_passes": list(self.unusable_passes) if self.unusable_passes is not None else None,
            "skipped_reason": self.skipped_reason,
            "config_source": self.config.source if self.config.found and not self.config.parse_error else "none",
            "duration_seconds": round(end - self.started, 1),
            "estimated_cost_usd": stats.cost_usd,
            "provider": self.provider,
            "models": sorted(stats.models),
            "fallback_sessions": stats.fallback_sessions,
            "session_caps": dict(stats.caps),
            "incomplete_passes": list(self.incomplete),
            "instructions": list(self.instructions),
            "refuted_by_rule": dict(self.refuted_by_rule),
            "suppressed": dict(self.suppressed),
            "capped": self.capped,
            "hold_audit": dict(self.hold_audit),
            "context_dirs": self.context_dirs,
            "linked_issues": self.linked_issues,
            "event": self.event,
            "carried_forward_from": self.carried_forward_from,
            "command": self.command,
            "command_result": self.command_result,
            "exports": [
                name for name, path in (
                    ("findings-file", self.findings_file_path), ("sarif-file", self.sarif_file_path),
                ) if path
            ],
            "transcript_files": len(self.transcripts.files) if self.transcripts is not None else 0,
            "sdk_version": versions.get("sdk"),
            "claude_code_version": versions.get("claude_code"),
        }

    def write_run_record(self, path: str, log: logging.Logger | None = None) -> None:
        """Write :meth:`record` to *path*.  A failure is logged and never raised."""
        try:
            target = Path(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(self.record(), indent=2) + "\n", encoding="utf-8")
        except Exception:
            (log or logger).warning("Could not write the run record", exc_info=True)

    # -- Action outputs -----------------------------------------------------

    def outputs(self) -> dict[str, str]:
        """The action outputs, each one line; ``""`` where nothing was measured."""

        def num(value: int | None) -> str:
            return "" if value is None else str(value)

        cost = self._cost()
        return {
            "outcome": self.outcome,
            "result": str(self.result) if self.result is not None else "",
            "findings-count": num(self.findings),
            "posted-count": num(self.posted),
            "blocking-count": num(self.blocking),
            "unanswered-count": num(self.unanswered),
            "omitted-files-count": num(self.omitted_files),
            "cost-usd": "" if cost is None else f"{cost:.4f}",
            "reviewed-sha": self.reviewed_sha or "",
            "run-record-path": self.run_record_path or "",
            "skipped-reason": self.skipped_reason or "",
            "findings-file-path": self.findings_file_path or "",
            "sarif-file-path": self.sarif_file_path or "",
        }

    def write_outputs(self, log: logging.Logger | None = None) -> None:
        """Append :meth:`outputs` to ``$GITHUB_OUTPUT`` when it is set."""
        target = os.environ.get("GITHUB_OUTPUT")
        if not target:
            return
        lines = []
        for name, value in self.outputs().items():
            if not _OUTPUT_NAME_RE.fullmatch(name):  # pragma: no cover - fixed names
                continue
            lines.append(f"{name}={_flatten(value)}\n")
        try:
            with open(target, "a", encoding="utf-8") as handle:
                handle.writelines(lines)
        except Exception:
            (log or logger).warning("Could not write the action outputs", exc_info=True)

    # -- Job summary --------------------------------------------------------

    def _item_lines(self, items: list[ReportItem], limit: int) -> list[str]:
        lines = [
            f"- {md_code(item.label, 20)} {md_code(item.location)} {md_code(item.title)}"
            for item in items[:limit]
        ]
        if len(items) > limit:
            lines.append(f"- and {len(items) - limit} more (see the log)")
        return lines

    def summary_markdown(self, *, limit: int = LIST_LIMIT) -> str:
        """The job summary.  Lists are clipped to *limit* items each."""
        result = self.result if self.result is not None else Result.FAILED_ERROR
        headline = _HEADLINES.get(result, str(result))
        if result is Result.FAILED_FINDINGS and self.mode == "dry-run":
            headline = "failed: findings would be posted"
        target = f"{md_code(self.repo)} PR #{self.pr}" if self.pr is not None else md_code(self.repo)
        lines = [
            f"## Answerable {self.mode}: {headline}",
            "",
            f"{target}, result `{result}`.",
        ]
        if result is Result.ERROR_ALLOWED:
            reason = _ALLOWED_ERROR_TEXT.get(self.error_allowed or "", "an error that on-error allows")
            lines += [
                "", f"> **Review did not run.** {reason}; `on-error` is `warn`, so the check "
                "passed. The job log says why.",
            ]
        if result is Result.FAILED_ERROR and self.failure_reason:
            lines += ["", f"The run ended with {md_code(self.failure_reason, 80)}; the job log says why."]
        if result is Result.WITHHELD and self.withheld_prs:
            numbers = ", ".join(f"#{n}" for n in self.withheld_prs[:limit])
            lines += [
                "", f"Other open pull requests at this commit have blocking unanswered "
                f"findings: {numbers}.",
            ]
        if result is Result.WITHHELD and self.displaced_prs:
            numbers = ", ".join(f"#{n}" for n in self.displaced_prs[:limit])
            lines += [
                "", f"This pull request comes from a fork, and pull requests from this repository "
                f"are open at its head commit: {numbers}. A review skipped for the fork would pass "
                "their review check, so this check fails while they are open at this commit. "
                "Closing this pull request does not restore their review check: push a commit to "
                "them, or re-run their own review job, before merging.",
            ]
        if result is Result.WITHHELD and self.fork_prs:
            numbers = ", ".join(f"#{n}" for n in self.fork_prs[:limit])
            lines += [
                "", f"This pull request comes from this repository, and pull requests from forks "
                f"are open at its head commit: {numbers}. A review skipped for a fork would pass "
                "this pull request's review check, so this check fails while they are open at "
                "this commit. Anyone who can open a pull request, with no rights in this "
                "repository, can open one from a fork at this commit, and it counts whether or "
                "not its workflow ran at this commit: close it (block the user if it happens "
                "again), then re-run this pull request's replies job, or push a commit to it. "
                "Where a fork's workflow did run here, its skipped review may be this pull "
                "request's review check. Closing them does not restore that review check: push a "
                "commit to this pull request, or re-run its own review job, before merging.",
            ]
        if result is Result.SKIPPED and self.skipped_reason:
            lines += ["", f"The review was skipped: {md_code(self.skipped_reason, 40)}."]
        if result is Result.CARRIED_FORWARD and self.carried_forward_from is not None:
            lines += [
                "", f"Review {self.carried_forward_from} reviewed this diff in full; its "
                "verdict was carried forward and no Claude session ran.",
            ]
        if self.command is not None:
            lines += [
                "", f"Command {md_code('/answerable ' + self.command, 40)}: "
                f"{md_code(self.command_result or 'unknown', 20)}.",
            ]
        rows: list[tuple[str, str]] = []
        for label, value, unit in (
            ("Findings after verification and dedupe", self.findings, ""),
            ("Posted or reopened", self.posted, ""),
            ("Blocking", self.blocking, ""),
            ("Unanswered", self.unanswered, ""),
            ("Files not reviewed", self.omitted_files, ""),
        ):
            if value is not None:
                rows.append((label, f"{value}{unit}"))
        for label, value in (
            ("Files left out by noise and path rules", self.excluded_files),
            ("Files reviewed in part", self.truncated_files),
        ):
            if value:
                rows.append((label, str(value)))
        rows += [(label, str(value)) for label, value in self.counts.items()]
        held = [*self.suppressed.items(), *([("max-findings", self.capped)] if self.capped else [])]
        rows += [
            (f"Not posted: {REASON_TEXT.get(reason, 'held back')}", str(count))
            for reason, count in held if count
        ]
        if self.hold_audit:
            rows.append(("Posted by the hold audit", str(sum(self.hold_audit.values()))))
        stats = self._stats()
        if stats.sessions:
            rows.append(("Claude sessions", str(stats.sessions)))
        if stats.fallback_sessions:
            rows.append(("Sessions served by another model", str(stats.fallback_sessions)))
        caps = sum(stats.caps.values())
        if caps:
            rows.append(("Sessions stopped at a cap", str(caps)))
        if stats.unreported_cost_sessions:
            rows.append(("Sessions stopped before reporting their cost", str(stats.unreported_cost_sessions)))
        cost = self._cost()
        if cost is not None:
            rows.append(("Estimated cost (USD)", f"{cost:.2f}"))
        if rows:
            lines += ["", "| | Count |", "|---|---|"]
            lines += [f"| {md_plain(label)} | {value} |" for label, value in rows]
        if self.posted_items:
            lines += ["", f"### {md_plain(self.posted_heading)} ({len(self.posted_items)})", ""]
            lines += self._item_lines(self.posted_items, limit)
        if self.not_posted_items:
            lines += ["", f"### Not posted by the noise settings ({len(self.not_posted_items)})", ""]
            lines += self._item_lines(self.not_posted_items, limit)
        if self.hold_audit_items:
            lines += ["", f"### Posted by the hold audit ({len(self.hold_audit_items)})", ""]
            lines += self._item_lines(self.hold_audit_items, limit)
        if self.unanswered_items:
            lines += ["", f"### Unanswered findings ({len(self.unanswered_items)})", ""]
            lines += self._item_lines(self.unanswered_items, limit)
        if self.non_blocking_items:
            lines += ["", f"### Unanswered, not blocking ({len(self.non_blocking_items)})", ""]
            lines += self._item_lines(self.non_blocking_items, limit)
        if self.not_reviewed_items:
            items = self.not_reviewed_items
            lines += ["", f"### Files not reviewed in full ({len(items)})", ""]
            lines += [f"- {md_code(reason, 20)} {md_code(path)}" for reason, path in items[:limit]]
            if len(items) > limit:
                lines.append(f"- and {len(items) - limit} more")
        if self.notes:
            lines += ["", "### Notes", ""]
            lines += [f"- {note}" for note in self.notes[:limit]]
        lines += ["", self._config_line()]
        if stats.models:
            models = ", ".join(md_code(name, 80) for name in sorted(stats.models)[:10])
            lines += ["", f"Models: {models}."]
        lines.append("")
        return "\n".join(lines)

    def _config_line(self) -> str:
        load = self.config
        if load.source == "default-branch":
            where = f"{md_code(load.path or '')} on the default branch {md_code(load.branch or '', 80)}"
            commit = f" at {md_code((load.sha or '')[:12], 20)}" if load.sha else ""
            state = "" if load.found else " (not found; built-in defaults)"
            if load.parse_error:
                state = " (does not parse; built-in defaults)"
            return f"Settings file: {where}{commit}{state}."
        if load.source == "local" and load.path:
            return f"Settings file: {md_code(load.path)} on the runner."
        return "Settings file: none."

    def write_job_summary(self, log: logging.Logger | None = None) -> None:
        """Append :meth:`summary_markdown` to ``$GITHUB_STEP_SUMMARY``.

        Only when it is set and the ``job_summary`` setting is on.  Lists are
        shortened until the text fits :data:`SUMMARY_MAX_BYTES`.
        """
        target = os.environ.get("GITHUB_STEP_SUMMARY")
        if not target or not self.job_summary:
            return
        try:
            text = fit_summary(self.summary_markdown, SUMMARY_MAX_BYTES)
            with open(target, "a", encoding="utf-8") as handle:
                handle.write(text)
        except Exception:
            (log or logger).warning("Could not write the job summary", exc_info=True)


def fit_summary(render: Any, max_bytes: int, limits: Iterable[int] = (LIST_LIMIT, 20, 5, 0)) -> str:
    """``render(limit=n)`` for the largest *n* in *limits* that fits *max_bytes*.

    Cut at a line boundary as a last resort.
    """
    text = ""
    for limit in limits:
        text = str(render(limit=limit))
        if len(text.encode("utf-8")) <= max_bytes:
            return text
    note = "\n(clipped)\n"
    budget = max_bytes - len(note.encode("utf-8"))
    clipped = text.encode("utf-8")[: max(budget, 0)].decode("utf-8", errors="ignore")
    return clipped[: clipped.rfind("\n") + 1] + note
