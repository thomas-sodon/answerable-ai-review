"""What became of each finding, as the findings file records it (answerable.ledger)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

from answerable.ledger import (
    FINDINGS_FILE_VERSION,
    STANDING,
    STATUSES,
    ExportMeta,
    FindingsLedger,
    finding_fields,
    findings_document,
)
from answerable.review import (
    DuplicateFinding,
    PersistingFinding,
    RefutedFinding,
    ReviewFinding,
    ReviewResult,
    ReviewThread,
    RevisedFinding,
    SuppressedFinding,
)

SECRET = "ghp_" + "a" * 36


def _f(title: str = "T", **overrides: Any) -> ReviewFinding:
    values: dict[str, Any] = {
        "file": "app/a.py", "line": 2, "severity": "bug", "title": title,
        "description": "D", "fix_plan": "F",
    }
    values.update(overrides)
    return ReviewFinding(**values)


def _thread() -> ReviewThread:
    return ReviewThread(thread_id="T1", comment_id=1, path="app/a.py", body="b", all_bodies="b",
                        is_resolved=True, line=2)


def _result(**fields: Any) -> ReviewResult:
    return ReviewResult(summary="sum", diff="d", **fields)


def _statuses(ledger: FindingsLedger) -> dict[str, str]:
    return {entry.finding.title: entry.status for entry in ledger.entries}


class TestOfReview:
    def test_every_kind_of_finding_is_recorded(self) -> None:
        kept, persisting, held, dup, refuted = _f("kept"), _f("persists"), _f("held"), _f("dup"), _f("refuted")
        original, revised = _f("orig", severity="nit"), _f("kept")
        ledger = FindingsLedger.of_review(_result(
            findings=[kept],
            persisting=[PersistingFinding(persisting, _thread(), "T1 by @alice", "still there")],
            suppressed=[SuppressedFinding(held, "min-confidence")],
            duplicates=[DuplicateFinding(dup, "C2 by @bob", "same point")],
            refuted=[RefutedFinding(refuted, "guarded above", rule="cache-ok")],
            revised=[RevisedFinding(original, revised, "is a bug")],
        ))
        assert _statuses(ledger) == {
            "kept": "unposted", "persists": "unposted", "held": "suppressed", "dup": "duplicate",
            "refuted": "refuted",
        }
        by_title = {e.finding.title: e for e in ledger.entries}
        assert (by_title["persists"].reason, by_title["persists"].repeats) == ("still there", "T1 by @alice")
        assert (by_title["held"].reason, by_title["dup"].repeats) == ("min-confidence", "C2 by @bob")
        assert (by_title["refuted"].reason, by_title["refuted"].refutation_rule) == ("guarded above", "cache-ok")
        assert ledger.revised == [(original, revised, "is a bug")]
        assert (ledger.summary, ledger.diff, ledger.complete) == ("sum", "d", ledger.complete)

    def test_a_disputed_match_waits_to_be_escalated(self) -> None:
        disputed = _f("disputed")
        ledger = FindingsLedger.of_review(_result(
            disputed_matches=[DuplicateFinding(disputed, "T1 by @bot", "same", thread=_thread())],
        ))
        (entry,) = ledger.entries
        assert (entry.status, entry.reason, entry.repeats) == ("unposted", "same", "T1 by @bot")
        ledger.settle(escalated=[disputed])
        assert entry.status == "escalated"

    def test_a_suppression_that_is_not_a_noise_reason_is_left_out(self) -> None:
        ledger = FindingsLedger.of_review(_result(suppressed=[SuppressedFinding(_f(), "made-up")]))
        assert ledger.entries == []

    def test_a_forged_refutation_rule_is_dropped(self) -> None:
        ledger = FindingsLedger.of_review(_result(refuted=[RefutedFinding(_f(), "r", rule="a b; DROP")]))
        assert ledger.entries[0].refutation_rule is None

    def test_a_mock_result_gives_an_empty_ledger(self) -> None:
        ledger = FindingsLedger.of_review(MagicMock())
        assert ledger.entries == [] and ledger.revised == [] and ledger.summary == ""
        assert ledger.diff == "" and ledger.complete is None


class TestSettle:
    def test_posting_settles_each_waiting_finding(self) -> None:
        a, b, c, d, e, f = (_f(t) for t in "abcdef")
        ledger = FindingsLedger.of_review(_result(findings=[a, b, c, d, e, f]))
        ledger.settle(**{
            "posted": [a], "reopened": [b], "tracked": [c], "existing-thread": [d],
            "escalated": [e], "capped": [f],
        })
        assert _statuses(ledger) == {
            "a": "posted", "b": "reopened", "c": "tracked", "d": "existing-thread", "e": "escalated",
            "f": "capped",
        }

    def test_the_same_object_is_matched_before_an_equal_one(self) -> None:
        first, twin = _f("same"), _f("same")
        ledger = FindingsLedger.of_review(_result(findings=[first, twin]))
        ledger.settle(posted=[twin])
        assert [e.status for e in ledger.entries] == ["unposted", "posted"]
        ledger.settle(capped=[_f("same")])  # an equal copy settles the one left
        assert [e.status for e in ledger.entries] == ["capped", "posted"]

    def test_a_duplicate_posted_after_all_is_settled_not_added(self) -> None:
        """A duplicate of a thread that was to be reopened, posted because the
        thread was not, is the same finding: it is recorded once, as posted."""
        dup = _f("dup")
        ledger = FindingsLedger.of_review(_result(duplicates=[DuplicateFinding(dup, "T0", "same")]))
        ledger.settle(posted=[dup])
        assert [(e.finding.title, e.status) for e in ledger.entries] == [("dup", "posted")]
        ledger.settle(posted=[_f("dup")])  # an equal copy is not that duplicate
        assert [(e.finding.title, e.status) for e in ledger.entries] == [("dup", "posted"), ("dup", "posted")]

    def test_a_finding_not_waiting_is_added(self) -> None:
        ledger = FindingsLedger()
        ledger.settle(posted=[_f("new")])
        assert _statuses(ledger) == {"new": "posted"}

    def test_unknown_statuses_and_non_lists_are_ignored(self) -> None:
        ledger = FindingsLedger.of_review(_result(findings=[_f()]))
        ledger.settle(approved=[_f()], posted=MagicMock(), capped=None)
        assert _statuses(ledger) == {"T": "unposted"}

    def test_settled_findings_are_not_settled_again(self) -> None:
        a = _f()
        ledger = FindingsLedger.of_review(_result(findings=[a]))
        ledger.settle(posted=[a])
        ledger.settle(capped=[a])
        assert [e.status for e in ledger.entries] == ["posted", "capped"]

    def test_counts_list_every_status(self) -> None:
        ledger = FindingsLedger.of_review(_result(findings=[_f()], refuted=[RefutedFinding(_f("r"), "x")]))
        counts = ledger.counts()
        assert list(counts) == list(STATUSES)
        assert (counts["unposted"], counts["refuted"], sum(counts.values())) == (1, 1, 2)

    def test_standing(self) -> None:
        standing = {"posted", "reopened", "existing-thread", "tracked", "escalated", "duplicate", "unposted"}
        assert standing == STANDING
        assert not {"refuted", "suppressed", "capped"} & STANDING


class TestFields:
    def test_the_documented_fields(self) -> None:
        finding = _f(category="security", pre_existing=True, rule="P1", trigger="x is 0",
                     confidence="high", suggested_code="y = 1")
        assert finding_fields(finding) == {
            "file": "app/a.py", "line": 2, "severity": "bug", "category": "security",
            "confidence": "high", "pre_existing": True, "rule": "P1", "title": "T",
            "description": "D", "fix_plan": "F", "trigger": "x is 0", "suggested_code": "y = 1",
        }

    def test_credentials_and_control_characters_are_removed(self) -> None:
        finding = _f(title=f"leak {SECRET}\x1b[31m", description=f"a\x00b\n\tc {SECRET}",
                     file=f"a\nb\x07/{SECRET}.py", fix_plan="\u202eF")
        fields = finding_fields(finding)
        text = json.dumps(fields)
        assert SECRET not in text and "\\u001b" not in text and "\\u0000" not in text
        assert fields["description"].startswith("ab\n\tc ")
        assert "\n" not in fields["file"] and "\x07" not in fields["file"]
        assert fields["title"].startswith("leak ")

    def test_forged_values_become_unknown(self) -> None:
        finding = SimpleNamespace(
            file=["x"], line=True, severity="critical", category="<b>", confidence="certain",
            pre_existing="yes", rule="a b", title=None, description=3, fix_plan=None, trigger=[],
            suggested_code=b"x",
        )
        assert finding_fields(finding) == {
            "file": "", "line": 0, "severity": "", "category": "other", "confidence": None,
            "pre_existing": False, "rule": None, "title": "", "description": "", "fix_plan": "",
            "trigger": "", "suggested_code": None,
        }

    def test_a_long_file_name_is_clipped(self) -> None:
        assert len(finding_fields(_f(file="a" * 5000))["file"]) == 1000

    def test_entry_json(self) -> None:
        ledger = FindingsLedger.of_review(_result(
            duplicates=[DuplicateFinding(_f(), "C2 by @bob\n" + "x" * 400, f"same {SECRET}")],
        ))
        entry = ledger.entries[0].as_json()
        assert entry["status"] == "duplicate"
        assert SECRET not in entry["reason"]
        assert "\n" not in entry["repeats"] and len(entry["repeats"]) == 300
        assert "refutation_rule" not in entry


class TestDocument:
    def test_the_document(self) -> None:
        a, b = _f("a"), _f("b")
        ledger = FindingsLedger.of_review(_result(
            findings=[a], refuted=[RefutedFinding(b, "no")],
            revised=[RevisedFinding(_f("a", severity="nit"), a, "worse")],
        ))
        ledger.settle(posted=[a])
        meta = ExportMeta(version="1.2.3", mode="review", repo="o/r", pr=5, head_sha="c" * 40, result="passed")
        doc = findings_document(ledger, meta)
        assert doc["version"] == FINDINGS_FILE_VERSION == 1
        assert {k: doc[k] for k in ("answerable_version", "mode", "repo", "pr", "head_sha", "result")} == {
            "answerable_version": "1.2.3", "mode": "review", "repo": "o/r", "pr": 5,
            "head_sha": "c" * 40, "result": "passed",
        }
        assert doc["summary"] == "sum"
        assert [(f["title"], f["status"]) for f in doc["findings"]] == [("a", "posted"), ("b", "refuted")]
        assert doc["counts"]["posted"] == 1 and doc["counts"]["refuted"] == 1
        assert doc["revised"] == [{
            "original": finding_fields(_f("a", severity="nit")), "revised": finding_fields(a), "reason": "worse",
        }]
        json.dumps(doc)  # serialisable

    def test_a_local_run_has_no_repo(self) -> None:
        doc = findings_document(FindingsLedger(), ExportMeta(version="1", mode="local"))
        assert (doc["repo"], doc["pr"], doc["findings"], doc["revised"]) == (None, None, [], [])
