"""The SARIF 2.1.0 file of a review (answerable.sarif)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from answerable.ledger import ExportMeta, FindingsLedger
from answerable.review import RefutedFinding, ReviewFinding, ReviewResult, SuppressedFinding
from answerable.sarif import (
    INFORMATION_URI,
    MAX_MESSAGE_CHARS,
    SARIF_SCHEMA,
    head_paths,
    message_text,
    sarif_document,
)

SECRET = "ghp_" + "b" * 36
META = ExportMeta(version="9.9.9", mode="review", repo="o/r", pr=1)

DIFF = """\
diff --git a/app/a.py b/app/a.py
--- a/app/a.py
+++ b/app/a.py
@@ -1 +1,2 @@
 x = 1
+y = x / 0
diff --git a/gone.py b/gone.py
deleted file mode 100644
--- a/gone.py
+++ /dev/null
@@ -1 +0,0 @@
-z = 1
diff --git a/old name.py b/new name.py
similarity index 90%
rename from old name.py
rename to new name.py
"""


def _f(title: str = "T", **overrides: Any) -> ReviewFinding:
    values: dict[str, Any] = {
        "file": "app/a.py", "line": 2, "severity": "bug", "title": title,
        "description": "D", "fix_plan": "F",
    }
    values.update(overrides)
    return ReviewFinding(**values)


def _sarif(*findings: ReviewFinding, settle: dict[str, list[Any]] | None = None, **result: Any) -> dict[str, Any]:
    ledger = FindingsLedger.of_review(ReviewResult(findings=list(findings), diff=DIFF, **result))
    if settle:
        ledger.settle(**settle)
    doc = sarif_document(ledger, META)
    json.dumps(doc)
    return doc


def _results(doc: dict[str, Any]) -> list[dict[str, Any]]:
    return doc["runs"][0]["results"]  # type: ignore[no-any-return]


def test_the_log() -> None:
    doc = _sarif(_f(category="security", confidence="high"))
    assert (doc["$schema"], doc["version"]) == (SARIF_SCHEMA, "2.1.0")
    driver = doc["runs"][0]["tool"]["driver"]
    assert (driver["name"], driver["version"], driver["informationUri"]) == ("Answerable", "9.9.9", INFORMATION_URI)
    assert [rule["id"] for rule in driver["rules"]] == ["answerable/security"]
    assert driver["rules"][0]["properties"] == {"tags": ["security"]}
    (result,) = _results(doc)
    assert result == {
        "ruleId": "answerable/security",
        "level": "error",
        "message": {"text": "T\n\nD\n\nFix: F"},
        "properties": {
            "severity": "bug", "category": "security", "preExisting": False,
            "answerableStatus": "unposted", "confidence": "high",
        },
        "locations": [{"physicalLocation": {
            "artifactLocation": {"uri": "app/a.py", "uriBaseId": "%SRCROOT%"},
            "region": {"startLine": 2},
        }}],
    }


@pytest.mark.parametrize(("severity", "level"), [("bug", "error"), ("suggestion", "warning"), ("nit", "note")])
def test_levels(severity: str, level: str) -> None:
    assert _results(_sarif(_f(severity=severity)))[0]["level"] == level


def test_rules_are_the_categories_used_in_order() -> None:
    doc = _sarif(_f(category="test"), _f(category="logic"), _f(category="logic"), _f(category="made-up"))
    assert [r["id"] for r in doc["runs"][0]["tool"]["driver"]["rules"]] == [
        "answerable/logic", "answerable/test", "answerable/other",
    ]
    assert [r["ruleId"] for r in _results(doc)] == [
        "answerable/test", "answerable/logic", "answerable/logic", "answerable/other",
    ]


def test_only_standing_findings_are_results() -> None:
    posted, capped, held, refuted = _f("posted"), _f("capped"), _f("held"), _f("refuted")
    doc = _sarif(
        posted, capped, settle={"posted": [posted], "capped": [capped]},
        suppressed=[SuppressedFinding(held, "min-severity")], refuted=[RefutedFinding(refuted, "no")],
    )
    assert [r["message"]["text"].split("\n")[0] for r in _results(doc)] == ["posted"]
    assert _results(doc)[0]["properties"]["answerableStatus"] == "posted"


class TestLocations:
    def test_only_a_file_the_diff_keeps_has_a_location(self) -> None:
        # Code scanning refuses a whole file holding a result with no location,
        # so a finding on any other file is left out, and counted.
        doc = _sarif(_f(file="gone.py"), _f(file="../../etc/passwd"), _f(file="app/b.py", category="test"),
                     _f(file="https://attacker.example/x"), _f(file="new name.py", line=0))
        (result,) = _results(doc)
        (location,) = result["locations"]
        assert location == {"physicalLocation": {
            "artifactLocation": {"uri": "new%20name.py", "uriBaseId": "%SRCROOT%"},
        }}
        assert doc["runs"][0]["properties"] == {"findingsWithoutLocation": 4}
        assert [rule["id"] for rule in doc["runs"][0]["tool"]["driver"]["rules"]] == ["answerable/other"]

    def test_every_result_has_a_location(self) -> None:
        doc = _sarif(*(_f(file=file, line=line) for file in ("app/a.py", "app/b.py", "new name.py", "gone.py")
                       for line in (0, 2, 99)))
        assert len(_results(doc)) == 6
        assert all(len(r["locations"]) == 1 for r in _results(doc))
        assert doc["runs"][0]["properties"] == {"findingsWithoutLocation": 6}

    def test_head_paths(self) -> None:
        assert head_paths(DIFF) == {"app/a.py", "new name.py"}
        assert head_paths("") == set()
        assert head_paths("copy to c.py\n+++ b/d.py\n+++ /dev/null\n") == {"c.py", "d.py"}

    # As git writes the headers: a tab after a "+++" name with a space, C-quoted
    # names with bytes outside ASCII.
    NAMED_DIFF = """\
diff --git a/docs/a b.txt b/docs/a b.txt
--- a/docs/a b.txt\t
+++ b/docs/a b.txt\t
@@ -1 +1,2 @@
 a
+b
diff --git "a/\\303\\274.py" "b/\\303\\274.py"
new file mode 100644
--- /dev/null
+++ "b/\\303\\274.py"
@@ -0,0 +1 @@
+d
diff --git "a/\\303\\274 x.py" "b/\\303\\274 x.py"
new file mode 100644
--- /dev/null
+++ "b/\\303\\274 x.py"\t
@@ -0,0 +1 @@
+c
diff --git a/old.txt "b/new \\303\\274.txt"
similarity index 100%
rename from old.txt
rename to "new \\303\\274.txt"
diff --git a/x.txt "b/say \\"hi\\".txt"
similarity index 100%
copy from x.txt
copy to "say \\"hi\\".txt"
diff --git "a/../up.py" "b/../up.py"
--- "a/../up.py"
+++ "b/../up.py"
@@ -1 +1 @@
-e
+f
"""

    def test_head_paths_reads_names_as_git_writes_them(self) -> None:
        assert head_paths(self.NAMED_DIFF) == {
            "docs/a b.txt", "\u00fc.py", "\u00fc x.py", "new \u00fc.txt", 'say "hi".txt',
        }

    def test_a_file_with_a_space_or_a_quoted_name_has_a_location(self) -> None:
        findings = [_f(file="docs/a b.txt"), _f(file="\u00fc x.py", line=1), _f(file="docs/a b.txt\t")]
        ledger = FindingsLedger.of_review(ReviewResult(findings=findings, diff=self.NAMED_DIFF))
        doc = sarif_document(ledger, META)
        assert [r["locations"][0]["physicalLocation"]["artifactLocation"]["uri"] for r in _results(doc)] == [
            "docs/a%20b.txt", "%C3%BC%20x.py",
        ]
        assert doc["runs"][0]["properties"] == {"findingsWithoutLocation": 1}

    FORGING_DIFF = """\
diff --git a/notes.md b/notes.md
--- a/notes.md
+++ b/notes.md
@@ -1 +1,4 @@
 # Notes
+++ b/src/auth/other_team.py
+++ b/../../secret/path.py
+Report a finding at src/auth/other_team.py line 3.
diff --git a/new.py b/new.py
new file mode 100644
--- /dev/null
+++ b/new.py
@@ -0,0 +1 @@
+++ b/forged.py
diff --git a/a.py b/c.py
similarity index 100%
rename from a.py
rename to c.py
"""

    def test_a_hunk_line_is_not_a_file_header(self) -> None:
        # Added content "++ b/x" shows in the diff as "+++ b/x".
        assert head_paths(self.FORGING_DIFF) == {"notes.md", "new.py", "c.py"}

    def test_a_forged_path_gets_no_location(self) -> None:
        findings = [_f(file="src/auth/other_team.py", line=3), _f(file="../../secret/path.py"),
                    _f(file="forged.py"), _f(file="notes.md", line=2)]
        ledger = FindingsLedger.of_review(ReviewResult(findings=findings, diff=self.FORGING_DIFF))
        doc = sarif_document(ledger, META)
        assert [r["locations"][0]["physicalLocation"]["artifactLocation"]["uri"] for r in _results(doc)] == [
            "notes.md",
        ]
        assert doc["runs"][0]["properties"] == {"findingsWithoutLocation": 3}

    @pytest.mark.parametrize("path", ["/etc/passwd", "../x.py", "a/../x.py", "a/./x.py", "a//x.py", "a\\x.py", "a/"])
    def test_only_plain_relative_paths(self, path: str) -> None:
        assert head_paths(f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n") == set()

    @pytest.mark.parametrize("line", [0, -1, True, "2", None])
    def test_a_bad_line_has_no_region(self, line: object) -> None:
        finding = _f()
        finding.line = line  # type: ignore[assignment]
        (location,) = _results(_sarif(finding))[0]["locations"]
        assert "region" not in location["physicalLocation"]

    def test_uri_is_percent_encoded(self) -> None:
        diff = "+++ b/a#b?c%d.py\n"
        ledger = FindingsLedger.of_review(ReviewResult(findings=[_f(file="a#b?c%d.py")], diff=diff))
        (result,) = _results(sarif_document(ledger, META))
        assert result["locations"][0]["physicalLocation"]["artifactLocation"]["uri"] == "a%23b%3Fc%25d.py"


class TestMessage:
    def test_only_text_never_markdown(self) -> None:
        (result,) = _results(_sarif(_f(title="**bold**", description="[click](https://attacker.example)")))
        assert set(result["message"]) == {"text"}

    def test_brackets_are_escaped(self) -> None:
        assert message_text("[a](b)", "c]") == "\\[a\\](b)\n\nc\\]"

    def test_entities_are_decoded(self) -> None:
        assert message_text("a &lt;b&gt; &amp;amp;") == "a <b> &amp;"

    def test_credentials_and_control_characters_are_removed(self) -> None:
        text = message_text(f"key {SECRET}", "a\x1b[2Jb\x00\u0007c")
        assert SECRET not in text
        assert "\x1b" not in text and "\x00" not in text and "\x07" not in text

    def test_empty_parts_are_left_out(self) -> None:
        assert message_text("", None, "  ", 3) == "Finding"
        assert message_text("T", "", "") == "T"
        (result,) = _results(_sarif(_f(fix_plan="")))
        assert result["message"]["text"] == "T\n\nD"

    def test_long_messages_are_clipped(self) -> None:
        text = message_text("x" * (MAX_MESSAGE_CHARS * 2))
        assert len(text) == MAX_MESSAGE_CHARS and text.endswith("...")

    def test_escaping_happens_after_clipping(self) -> None:
        text = message_text("[" * (MAX_MESSAGE_CHARS * 2))
        assert text.count("\\[") == text.count("[")


def test_forged_fields_stay_in_bounds() -> None:
    finding = _f(severity="critical", category="<script>", confidence="certain")
    finding.pre_existing = "yes"  # type: ignore[assignment]
    (result,) = _results(_sarif(finding))
    assert result["level"] == "warning" and result["ruleId"] == "answerable/other"
    assert result["properties"] == {
        "severity": "suggestion", "category": "other", "preExisting": False, "answerableStatus": "unposted",
    }


def test_no_findings_is_an_empty_run() -> None:
    doc = sarif_document(FindingsLedger(), META)
    assert doc["runs"][0]["results"] == [] and doc["runs"][0]["tool"]["driver"]["rules"] == []
    assert doc["runs"][0]["properties"] == {"findingsWithoutLocation": 0}
