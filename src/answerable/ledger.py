"""What became of each finding of a review, for the findings file (``findings_file``).

:meth:`FindingsLedger.of_review` records every finding of a review's result:
the ones verification refuted, the ones dedupe matched to feedback already on
the pull request, the ones the noise settings held back, and the rest, which
wait to be posted.  :meth:`FindingsLedger.settle` then records what posting
did with those (or, in a dry run and a local review, what it would do).
:func:`findings_document` turns the ledger into the findings file's JSON
(:data:`FINDINGS_FILE_VERSION`); :mod:`answerable.sarif` reads it too.

Every text is the cleaned text Answerable posts (cleaned once when the model
wrote it, :func:`~answerable.sanitize.clean_model_text`), with credentials
scrubbed once more and control characters dropped.  The file a finding
names, which the model wrote and nothing cleans, is flattened to one line
and scrubbed too.  Every reader uses ``getattr``, so test doubles work.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from answerable.noise import SUPPRESS_REASONS, normalize_category, normalize_confidence
from answerable.rules import RULE_ID_RE
from answerable.sanitize import scrub_secrets
from answerable.settings import SEVERITIES

FINDINGS_FILE_VERSION = 1

# What became of a finding, and what each means.
STATUSES: dict[str, str] = {
    "posted": "posted as a new comment or Additional findings line",
    "reopened": "a bug replied to on its resolved or outdated thread, which was reopened",
    "existing-thread": "not posted: one of Answerable's open threads already raises it",
    "tracked": "not posted: an open issue tracks it",
    "escalated": "not posted: disputed on its thread, so escalated to an issue",
    "capped": "not posted: past max-findings",
    "unposted": "not posted: the run ended before posting",
    "suppressed": "not posted: held back by the noise settings",
    "duplicate": "not posted: repeats feedback already on the pull request",
    "refuted": "dropped: verification disproved it",
}
# The statuses of a finding the review stands behind: it survived verification
# and the noise settings.  A duplicate counts: dedupe drops it only because it
# was raised on the pull request already.
STANDING: frozenset[str] = frozenset({
    "posted", "reopened", "existing-thread", "tracked", "escalated", "duplicate", "unposted",
})


def _clean(value: object) -> str:
    """*value* as text: credentials scrubbed, control characters but newline and tab dropped."""
    if not isinstance(value, str):
        return ""
    text = "".join(ch for ch in value if ch in "\n\t" or (ord(ch) >= 32 and ord(ch) != 127))
    return scrub_secrets(text)


def _one_line(value: object, limit: int = 1000) -> str:
    """*value* as one line of at most *limit* characters (see :func:`_clean`)."""
    text = " ".join(_clean(value).split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _line(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _rule(value: object) -> str | None:
    return value if isinstance(value, str) and RULE_ID_RE.fullmatch(value) else None


def finding_fields(finding: object) -> dict[str, Any]:
    """The findings file's fields of one finding (``severity``, ``file`` ... ``suggested_code``)."""
    severity = getattr(finding, "severity", None)
    code = getattr(finding, "suggested_code", None)
    return {
        "file": _one_line(getattr(finding, "file", "")),
        "line": _line(getattr(finding, "line", 0)),
        "severity": severity if severity in SEVERITIES else "",
        "category": normalize_category(getattr(finding, "category", None)),
        "confidence": normalize_confidence(getattr(finding, "confidence", None)),
        "pre_existing": getattr(finding, "pre_existing", False) is True,
        "rule": _rule(getattr(finding, "rule", None)),
        "title": _one_line(getattr(finding, "title", "")),
        "description": _clean(getattr(finding, "description", "")),
        "fix_plan": _clean(getattr(finding, "fix_plan", "")),
        "trigger": _one_line(getattr(finding, "trigger", "")),
        "suggested_code": _clean(code) if isinstance(code, str) and code else None,
    }


@dataclass
class LedgerEntry:
    """One finding and what became of it (a :data:`STATUSES` key).

    *reason* is why (the verifier's or dedupe's words, or a noise reason);
    *refutation_rule* the exclusion or learning a refutation cites;
    *repeats* the existing feedback a duplicate repeats, or the thread a
    reopened bug persists on.
    """

    finding: Any
    status: str
    reason: str | None = None
    refutation_rule: str | None = None
    repeats: str | None = None

    def as_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {"status": self.status}
        out["reason"] = _clean(self.reason) if self.reason else None
        if self.refutation_rule is not None:
            out["refutation_rule"] = self.refutation_rule
        if self.repeats is not None:
            out["repeats"] = _one_line(self.repeats, 300)
        return {**out, **finding_fields(self.finding)}


def _items(value: object) -> list[Any]:
    return list(value) if isinstance(value, list) else []


@dataclass
class FindingsLedger:
    """Every finding of one review and what became of it."""

    entries: list[LedgerEntry] = field(default_factory=list)
    # (original, revised, reason) of each correction verification made; the
    # revised finding is also in ``entries``, under what became of it.
    revised: list[tuple[Any, Any, str]] = field(default_factory=list)
    summary: str = ""
    diff: str = ""
    complete: bool | None = None

    @classmethod
    def of_review(cls, result: object) -> FindingsLedger:
        """The findings of a review's *result* (:class:`~answerable.review.ReviewResult`).

        Its kept findings, the bugs dedupe found persisting on resolved
        threads, and the findings dedupe matched to a thread whose last reply
        disputes them are ``unposted`` until :meth:`settle` says otherwise.
        """
        complete = getattr(result, "complete", None)
        diff = getattr(result, "diff", "")
        ledger = cls(
            summary=_clean(getattr(result, "summary", "")),
            diff=diff if isinstance(diff, str) else "",
            complete=complete if isinstance(complete, bool) else None,
        )
        for finding in _items(getattr(result, "findings", None)):
            ledger.entries.append(LedgerEntry(finding, "unposted"))
        for name in ("persisting", "disputed_matches"):
            for item in _items(getattr(result, name, None)):
                ledger.entries.append(LedgerEntry(
                    getattr(item, "finding", None), "unposted",
                    reason=getattr(item, "reason", None), repeats=getattr(item, "existing", None),
                ))
        for item in _items(getattr(result, "suppressed", None)):
            reason = getattr(item, "reason", None)
            if reason in SUPPRESS_REASONS:
                ledger.entries.append(LedgerEntry(getattr(item, "finding", None), "suppressed", reason))
        for item in _items(getattr(result, "duplicates", None)):
            ledger.entries.append(LedgerEntry(
                getattr(item, "finding", None), "duplicate",
                reason=getattr(item, "reason", None), repeats=getattr(item, "existing", None),
            ))
        for item in _items(getattr(result, "refuted", None)):
            ledger.entries.append(LedgerEntry(
                getattr(item, "finding", None), "refuted", reason=getattr(item, "reason", None),
                refutation_rule=_rule(getattr(item, "rule", None)),
            ))
        for item in _items(getattr(result, "revised", None)):
            reason = getattr(item, "reason", "")
            ledger.revised.append((
                getattr(item, "original", None), getattr(item, "revised", None),
                reason if isinstance(reason, str) else "",
            ))
        return ledger

    def _waiting(self, finding: object) -> LedgerEntry | None:
        """The ``unposted`` entry of *finding*: the same object, else an equal one.

        Else the ``duplicate`` entry of the same object: a duplicate held back
        only by a thread posting was to reopen, posted when it was not
        (:class:`~answerable.review.PersistingFinding`).
        """
        waiting = [entry for entry in self.entries if entry.status == "unposted"]
        for entry in waiting:
            if entry.finding is finding:
                return entry
        for entry in waiting:
            try:
                if entry.finding == finding:
                    return entry
            except Exception:  # pragma: no cover - a finding whose == raises
                continue
        for entry in self.entries:
            if entry.status == "duplicate" and entry.finding is finding:
                return entry
        return None

    def settle(self, **by_status: object) -> None:
        """Record what posting did: ``settle(posted=[...], tracked=[...])``.

        Each keyword is a :data:`STATUSES` key; anything but a list is
        ignored.  A finding not waiting in the ledger is added.
        """
        for status, findings in by_status.items():
            if status not in STATUSES or not isinstance(findings, list):
                continue
            for finding in findings:
                entry = self._waiting(finding)
                if entry is None:
                    self.entries.append(LedgerEntry(finding, status))
                else:
                    entry.status = status

    def standing(self) -> list[LedgerEntry]:
        """The entries of findings the review stands behind (:data:`STANDING`)."""
        return [entry for entry in self.entries if entry.status in STANDING]

    def counts(self) -> dict[str, int]:
        """Entries per status, every status listed."""
        counts = dict.fromkeys(STATUSES, 0)
        for entry in self.entries:
            counts[entry.status] = counts.get(entry.status, 0) + 1
        return counts


@dataclass(frozen=True)
class ExportMeta:
    """What the findings and SARIF files say about the run itself."""

    version: str
    mode: str
    repo: str = ""
    pr: int | None = None
    head_sha: str | None = None
    result: str | None = None


def findings_document(ledger: FindingsLedger, meta: ExportMeta) -> dict[str, Any]:
    """The findings file: version :data:`FINDINGS_FILE_VERSION` (see docs/REFERENCE.md)."""
    return {
        "version": FINDINGS_FILE_VERSION,
        "answerable_version": meta.version,
        "mode": meta.mode,
        "repo": meta.repo or None,
        "pr": meta.pr,
        "head_sha": meta.head_sha,
        "result": meta.result,
        "complete": ledger.complete,
        "summary": ledger.summary,
        "counts": ledger.counts(),
        "findings": [entry.as_json() for entry in ledger.entries],
        "revised": [
            {
                "original": finding_fields(original),
                "revised": finding_fields(revised),
                "reason": _clean(reason) or None,
            }
            for original, revised, reason in ledger.revised
        ],
    }
