"""answerable.noise: the facts a finding may claim, and which findings are posted."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest

from answerable.noise import (
    DiffFacts,
    NoisePolicy,
    confidence_rank,
    normalize_category,
    normalize_confidence,
    severity_rank,
)
from answerable.policy import GatePolicy
from answerable.scope import Coverage
from answerable.settings import PROFILES, SPEC_BY_NAME, coerce, resolve


@dataclass
class F:
    """A finding as the noise rules read it; the CLI's doubles lack these fields."""

    severity: str = "suggestion"
    file: str = "a.py"
    line: int = 1
    category: str = "other"
    pre_existing: bool = False
    confidence: str | None = None
    title: str = "t"
    reported_severity: str = ""


@dataclass
class Bare:
    """A finding with none of the new fields, like the CLI tests' FakeFinding."""

    severity: str
    file: str = "a.py"
    line: int = 1
    extra: dict[str, Any] = field(default_factory=dict)


def _policy(**values: Any) -> NoisePolicy:
    return NoisePolicy.from_settings(resolve([("file", values)]))


# -- Normalising the model's words ------------------------------------------------


@pytest.mark.parametrize(("value", "expected"), [
    ("security", "security"),
    (" Security ", "security"),
    ("error_handling", "error-handling"),
    ("Error Handling", "error-handling"),
    ("errors", "error-handling"),
    ("other", "other"),
    ("style", "other"),
    ("security<!--", "other"),
    ("", "other"),
    (None, "other"),
    (3, "other"),
    (["security"], "other"),
])
def test_unknown_categories_are_other(value: object, expected: str) -> None:
    assert normalize_category(value) == expected


@pytest.mark.parametrize(("value", "expected"), [
    ("high", "high"), (" Medium ", "medium"), ("low", "low"),
    ("certain", None), ("", None), (None, None), (0.9, None), (True, None),
])
def test_confidence_is_one_of_three_words(value: object, expected: str | None) -> None:
    assert normalize_confidence(value) == expected


def test_ranks() -> None:
    assert [severity_rank(s) for s in ("nit", "suggestion", "bug")] == [0, 1, 2]
    assert severity_rank("weird") == 1
    assert [confidence_rank(c) for c in (None, "low", "medium", "high", "weird")] == [0, 1, 2, 3, 0]


# -- Filters ------------------------------------------------------------------------


def test_defaults_hold_nothing_back() -> None:
    policy = NoisePolicy.from_settings(resolve([]))
    assert policy == NoisePolicy()
    findings = [
        F("nit", confidence="low"), F("bug", pre_existing=True), F(category="test"),
        Bare("nit"), Bare("weird"),
    ]
    kept, held = policy.split(findings)
    assert kept == findings and held == []
    assert policy.cap(findings) == (findings, [])
    assert policy.blocking(findings) == findings


def test_min_severity() -> None:
    policy = _policy(min_severity="suggestion")
    kept, held = policy.split([F("nit"), F("suggestion"), F("bug")])
    assert [f.severity for f in kept] == ["suggestion", "bug"]
    assert [(f.severity, why) for f, why in held] == [("nit", "min-severity")]
    kept, held = _policy(min_severity="bug").split([F("suggestion"), F("bug")])
    assert [f.severity for f in kept] == ["bug"]


def test_min_confidence_never_drops_a_bug_or_an_unjudged_finding() -> None:
    policy = _policy(min_confidence="high")
    findings = [
        F("bug", confidence="low"), F("suggestion", confidence="medium"),
        F("suggestion", confidence="high"), F("nit", confidence=None), Bare("nit"),
    ]
    kept, held = policy.split(findings)
    assert kept == [findings[0], findings[2], findings[3], findings[4]]
    assert held == [(findings[1], "min-confidence")]


def test_ignore_categories_never_drops_a_bug() -> None:
    policy = _policy(ignore_categories=["performance", "test"])
    findings = [
        F("bug", category="performance"), F("suggestion", category="performance"),
        F("nit", category="Test"), F("suggestion", category="security"), Bare("nit"),
    ]
    kept, held = policy.split(findings)
    assert kept == [findings[0], findings[3], findings[4]]
    assert [why for _, why in held] == ["ignore-categories", "ignore-categories"]


def _revised_down(**kw: Any) -> F:
    """A bug the review reported and the verifier revised to a suggestion: the gate judges it a bug."""
    return F("suggestion", reported_severity="bug", confidence="low", category="security", **kw)


@pytest.mark.parametrize("values", [
    {"min_severity": "bug"}, {"min_confidence": "medium"}, {"ignore_categories": ["security"]},
    {"profile": "quiet"},
])
def test_a_bug_revised_down_is_still_a_bug_to_the_filters(values: dict[str, Any]) -> None:
    finding = _revised_down()
    assert GatePolicy(fail_on="bug").blocks_finding(finding)
    assert _policy(**values).split([finding]) == ([finding], [])


def test_a_revision_up_counts_too() -> None:
    raised = F("bug", reported_severity="nit", confidence="low", category="security")
    assert _policy(min_confidence="high", ignore_categories=["security"]).split([raised]) == ([raised], [])
    # Only the higher of the two counts: a nit revised to a suggestion is a suggestion.
    nit = F("suggestion", reported_severity="nit")
    assert _policy(min_severity="suggestion").split([nit]) == ([nit], [])


def test_the_cap_never_drops_a_bug_revised_down_and_ranks_it_as_one() -> None:
    findings = [F("suggestion", "a.py", 1, confidence="high"), F("suggestion", "a.py", 2, confidence="high"),
                _revised_down(line=3)]
    posted, capped = NoisePolicy(max_findings=2).cap(findings)
    assert findings[2] in posted
    assert capped == [findings[1]]


def test_pre_existing_omit_holds_back_even_bugs() -> None:
    policy = _policy(pre_existing="omit")
    findings = [F("bug", pre_existing=True), F("bug"), Bare("bug")]
    kept, held = policy.split(findings)
    assert kept == findings[1:]
    assert held == [(findings[0], "pre-existing")]


def test_pre_existing_must_be_a_real_true() -> None:
    policy = _policy(pre_existing="omit")
    forged = F("bug")
    forged.pre_existing = "yes"  # type: ignore[assignment]
    assert policy.split([forged]) == ([forged], [])


def test_reasons_are_checked_in_order() -> None:
    policy = _policy(min_severity="suggestion", min_confidence="high", ignore_categories=["test"],
                     pre_existing="omit")
    assert policy.reason(F("nit", category="test", confidence="low", pre_existing=True)) == "min-severity"
    assert policy.reason(F(category="test", confidence="low", pre_existing=True)) == "min-confidence"
    assert policy.reason(F(category="test", confidence="high", pre_existing=True)) == "ignore-categories"
    assert policy.reason(F(confidence="high", pre_existing=True)) == "pre-existing"
    assert policy.reason(F(confidence="high")) is None


# -- The cap ------------------------------------------------------------------------


def test_cap_keeps_the_most_severe_then_the_surest_in_order() -> None:
    findings = [
        F("nit", "a.py", 1), F("suggestion", "b.py", 9, confidence="low"),
        F("suggestion", "b.py", 2, confidence="high"), F("suggestion", "a.py", 5),
        F("nit", "a.py", 0),
    ]
    posted, capped = NoisePolicy(max_findings=2).cap(findings)
    assert posted == [findings[1], findings[2]]  # original order kept
    assert capped == [findings[0], findings[3], findings[4]]


def test_cap_ties_break_by_file_then_line() -> None:
    findings = [F("nit", "b.py", 1), F("nit", "a.py", 7), F("nit", "a.py", 3)]
    posted, capped = NoisePolicy(max_findings=1).cap(findings)
    assert posted == [findings[2]]
    assert capped == findings[:2]


def test_cap_never_drops_a_bug_and_bugs_count() -> None:
    findings = [F("suggestion"), F("bug", line=2), F("bug", line=3), F("bug", line=4)]
    posted, capped = NoisePolicy(max_findings=2).cap(findings)
    assert posted == findings[1:]
    assert capped == [findings[0]]


def test_cap_zero_means_no_limit_and_odd_lines_do_not_crash() -> None:
    findings = [F(line=True), Bare("nit"), F(line="x")]  # type: ignore[arg-type]
    assert NoisePolicy().cap(findings) == (findings, [])
    posted, capped = NoisePolicy(max_findings=1).cap(findings)
    assert len(posted) == 1 and len(capped) == 2


# -- The gate -----------------------------------------------------------------------


@pytest.mark.parametrize(("mode", "blocks"), [("block", True), ("non-blocking", False), ("omit", True)])
def test_only_non_blocking_lets_a_pre_existing_finding_pass(mode: str, blocks: bool) -> None:
    policy = _policy(pre_existing=mode)
    old, new = F("bug", pre_existing=True), F("bug")
    assert policy.blocking([old, new]) == ([old, new] if blocks else [new])
    assert policy.non_blocking(Bare("bug")) is False


# -- Settings and profiles ------------------------------------------------------------


def test_new_settings_default_to_todays_behaviour() -> None:
    settings = resolve([])
    assert (settings.profile, settings.min_severity, settings.min_confidence) == ("standard", "nit", "low")
    assert (settings.ignore_categories, settings.pre_existing, settings.max_findings) == ([], "block", 0)
    assert settings.agent_prompt is False
    assert settings.effort == "high"


@pytest.mark.parametrize("name", list(PROFILES))
def test_every_profile_resolves(name: str) -> None:
    settings = resolve([("file", {"profile": name})])
    for key, value in PROFILES[name].items():
        assert settings.get(key) == value
        assert settings.source(key) == "profile"


def test_quiet_profile_sets_its_values() -> None:
    settings = resolve([("cli", {"profile": "quiet"})])
    policy = NoisePolicy.from_settings(settings)
    assert (policy.min_severity, policy.min_confidence, policy.max_findings) == ("bug", "medium", 5)


def test_thorough_profile_raises_effort() -> None:
    assert resolve([("env", {"profile": "thorough"})]).effort == "xhigh"


def test_a_setting_given_anywhere_wins_over_the_profile() -> None:
    # The profile from the command line, the value from the file: the file wins.
    settings = resolve([("file", {"max_findings": 50}), ("cli", {"profile": "quiet"})])
    assert settings.max_findings == 50
    assert settings.source("max_findings") == "file"
    assert settings.min_severity == "bug"
    settings = resolve([("file", {"profile": "thorough"}), ("cli", {"effort": "low"})])
    assert settings.effort == "low"


def test_standard_profile_changes_nothing() -> None:
    assert resolve([("file", {"profile": "standard"})]).as_dict() == {
        **resolve([]).as_dict(), "profile": "standard",
    }


@pytest.mark.parametrize(("name", "value"), [
    ("profile", "loud"),
    ("min_severity", "critical"),
    ("min_confidence", "certain"),
    ("pre_existing", "ignore"),
    ("max_findings", -1),
    ("ignore_categories", ["style"]),
    ("ignore_categories", "security,styling"),
])
def test_bad_values_are_refused(name: str, value: object) -> None:
    with pytest.raises(ValueError):
        coerce(SPEC_BY_NAME[name], value, origin="file")


def test_ignore_categories_parse_from_text() -> None:
    assert coerce(SPEC_BY_NAME["ignore_categories"], "performance, test\nother", origin="env") == [
        "performance", "test", "other",
    ]


@pytest.mark.parametrize("name", [
    "profile", "min_severity", "min_confidence", "ignore_categories", "pre_existing",
    "max_findings", "agent_prompt",
])
def test_noise_settings_come_from_the_trusted_layers(name: str) -> None:
    spec = SPEC_BY_NAME[name]
    assert spec.file_ok and spec.input and spec.cli


def test_a_profile_may_not_set_what_a_file_may_not() -> None:
    from answerable.settings import SPECS, _check_profiles

    _check_profiles(SPECS, PROFILES)
    with pytest.raises(AssertionError, match="which it may not"):
        _check_profiles(SPECS, {**PROFILES, "quiet": {"marker_key": "x" * 20}})
    with pytest.raises(AssertionError, match="which it may not"):
        _check_profiles(SPECS, {**PROFILES, "quiet": {"profile": "quiet"}})
    with pytest.raises(AssertionError, match="choices"):
        _check_profiles(SPECS, {**PROFILES, "extra": {}})


# -- What the diff shows ----------------------------------------------------------------


DIFF = """\
diff --git a/app/a.py b/app/a.py
index 1..2 100644
--- a/app/a.py
+++ b/app/a.py
@@ -1,4 +1,5 @@
 one
+two
 three
-four
+five
 six
@@ -20,2 +21,3 @@ def f():
 x
+y
 z
diff --git a/new.py b/new.py
new file mode 100644
--- /dev/null
+++ b/new.py
@@ -0,0 +1,2 @@
+a
+b
diff --git a/old.py b/moved.py
similarity index 90%
rename from old.py
rename to moved.py
--- a/old.py
+++ b/moved.py
@@ -3,1 +3,1 @@
-p
+q
diff --git a/gone.py b/gone.py
deleted file mode 100644
--- a/gone.py
+++ /dev/null
@@ -1,2 +0,0 @@
-a
-b
diff --git a/img.png b/img.png
Binary files a/img.png and b/img.png differ
diff --git a/tricky.py b/tricky.py
--- a/tricky.py
+++ b/tricky.py
@@ -1,2 +1,3 @@
 keep
++++ b/other.py
--- a/other.py
"""


def test_added_lines_follow_the_hunks() -> None:
    facts = DiffFacts.of(DIFF)
    assert facts.added["app/a.py"] == {2, 4, 22}
    assert facts.added["new.py"] == {1, 2}
    assert facts.added["tricky.py"] == {2}  # an added line that looks like a header
    assert "other.py" not in facts.paths


@pytest.mark.parametrize(("file", "line", "confirmed"), [
    ("app/a.py", 1, True),     # context: in code the PR did not change
    ("app/a.py", 3, True),
    ("app/a.py", 2, False),    # added
    ("app/a.py", 4, False),    # added in place of a removed line
    ("app/a.py", 22, False),
    ("app/a.py", 21, True),
    ("app/a.py", 0, False),    # no line
    ("app/a.py", -3, False),
    ("new.py", 1, False),      # a new file has no old code
    ("new.py", 9, False),
    ("moved.py", 1, False),    # renamed
    ("gone.py", 1, False),     # deleted
    ("img.png", 1, True),      # named by the diff, no hunks
    ("untouched.py", 5, True), # not in the diff at all
])
def test_confirms_pre_existing(file: str, line: int, confirmed: bool) -> None:
    assert DiffFacts.of(DIFF).confirms_pre_existing(file, line) is confirmed


@pytest.mark.parametrize(("file", "line"), [(None, 1), ("a.py", "3"), ("a.py", True), (["a.py"], 1)])
def test_odd_places_are_never_confirmed(file: object, line: object) -> None:
    assert DiffFacts.of(DIFF).confirms_pre_existing(file, line) is False


def test_copied_files_are_fresh() -> None:
    diff = "diff --git a/a.py b/b.py\nsimilarity index 100%\ncopy from a.py\ncopy to b.py\n"
    facts = DiffFacts.of(diff)
    assert facts.fresh == {"b.py"}
    assert not facts.confirms_pre_existing("b.py", 1)


def test_files_the_run_could_not_read_are_never_confirmed() -> None:
    coverage = Coverage(omitted=[("big.py", "size"), ("app/a.py", "size")])
    facts = DiffFacts.of(DIFF, coverage)
    assert facts.unknown == {"big.py"}
    assert not facts.confirms_pre_existing("big.py", 3)
    assert facts.confirms_pre_existing("untouched.py", 3)


def test_an_unlisted_diff_confirms_only_the_files_it_shows() -> None:
    facts = DiffFacts.of(DIFF, Coverage(unlisted=4))
    assert not facts.confirms_pre_existing("untouched.py", 3)
    assert facts.confirms_pre_existing("app/a.py", 1)


def test_no_diff_confirms_nothing_it_shows() -> None:
    for diff in ("", None, 42):
        facts = DiffFacts.of(diff)
        assert facts.paths == frozenset()
        assert facts.confirms_pre_existing("a.py", 0) is False


# Git C-quotes a name with bytes outside ASCII, or with a quote, a backslash or a
# control character in it.
QUOTED = """\
diff --git "a/src/caf\\303\\251.py" "b/src/caf\\303\\251.py"
index 1111111..2222222 100644
--- "a/src/caf\\303\\251.py"
+++ "b/src/caf\\303\\251.py"
@@ -1,2 +1,3 @@
 one
+two = 1 / 0
 three
diff --git "a/say \\"hi\\".py" "b/say \\"hi\\".py"
new file mode 100644
--- /dev/null
+++ "b/say \\"hi\\".py"
@@ -0,0 +1 @@
+print("hi")
diff --git "a/pic\\tone.png" "b/pic\\tone.png"
Binary files "a/pic\\tone.png" and "b/pic\\tone.png" differ
diff --git "a/old\\303\\251.py" "b/old\\303\\251.py"
deleted file mode 100644
--- "a/old\\303\\251.py"
+++ /dev/null
@@ -1 +0,0 @@
-x
"""


def test_quoted_names_are_read_as_the_files_they_name() -> None:
    facts = DiffFacts.of(QUOTED)
    assert facts.paths == {"src/café.py", 'say "hi".py', "pic\tone.png", "oldé.py"}
    assert facts.added["src/café.py"] == {2}
    assert facts.fresh == {'say "hi".py', "oldé.py"}


@pytest.mark.parametrize(("file", "line", "confirmed"), [
    ("src/café.py", 2, False),           # added
    ("src/café.py", 1, True),            # context
    ('say "hi".py', 1, False),           # a new file
    ("oldé.py", 1, False),               # deleted
    ("src/caf\\303\\251.py", 2, False),  # the name as git wrote it
    ("untouched.py", 5, False),          # the diff names files in a form a finding may not use
])
def test_a_diff_with_quoted_names_confirms_only_what_it_shows(file: str, line: int, confirmed: bool) -> None:
    assert DiffFacts.of(QUOTED).confirms_pre_existing(file, line) is confirmed


@pytest.mark.parametrize("header", [
    'diff --git "a/x\\303.py" "b/x\\303',  # never closed
    "diff --git a/x.py",                      # no b/ path at all
])
def test_a_file_whose_name_cannot_be_read_confirms_nothing_outside_the_diff(header: str) -> None:
    facts = DiffFacts.of(header + "\n@@ -1,1 +1,2 @@\n one\n+two\n" + DIFF)
    assert not facts.confirms_pre_existing("untouched.py", 5)
    assert not facts.confirms_pre_existing("x.py", 2)
    assert facts.confirms_pre_existing("app/a.py", 1)


# Git ends a "---" or "+++" line with a tab when the name it gives holds a space.
SPACED = (
    "diff --git a/docs/a b.txt b/docs/a b.txt\n"
    "index 1111111..2222222 100644\n"
    "--- a/docs/a b.txt\t\n"
    "+++ b/docs/a b.txt\t\n"
    "@@ -1,2 +1,3 @@\n one\n+two\n three\n"
)
SPACED_QUOTED = (
    'diff --git "a/caf\\303\\251 x.py" "b/caf\\303\\251 x.py"\n'
    "index 1111111..2222222 100644\n"
    '--- "a/caf\\303\\251 x.py"\t\n'
    '+++ "b/caf\\303\\251 x.py"\t\n'
    "@@ -1 +1,2 @@\n one\n+x = 1\n"
)


def test_a_name_with_a_space_is_read_without_gits_tab() -> None:
    facts = DiffFacts.of(SPACED + SPACED_QUOTED)
    assert facts.paths == {"docs/a b.txt", "café x.py"}
    assert facts.added == {"docs/a b.txt": {2}, "café x.py": {2}}


@pytest.mark.parametrize(("file", "line", "confirmed"), [
    ("docs/a b.txt", 2, False),  # added
    ("docs/a b.txt", 1, True),   # context
    ("other.py", 4, True),       # a file the diff does not touch
])
def test_a_diff_with_a_spaced_name_confirms_only_what_it_shows(file: str, line: int, confirmed: bool) -> None:
    assert DiffFacts.of(SPACED).confirms_pre_existing(file, line) is confirmed


# New files with no hunks in a directory whose name ends in " b": the
# "diff --git" line is all that names them.
HUNKLESS = (
    "diff --git a/tools b/vendor/blob.bin b/tools b/vendor/blob.bin\n"
    "new file mode 100644\n"
    "index 0000000..207d0f5\n"
    "Binary files /dev/null and b/tools b/vendor/blob.bin differ\n"
    "diff --git a/tools b/vendor/empty.py b/tools b/vendor/empty.py\n"
    "new file mode 100644\n"
    "index 0000000..e69de29\n"
    "diff --git a/x b/run.sh b/x b/run.sh\n"
    "old mode 100644\n"
    "new mode 100755\n"
)


def test_a_new_file_with_no_hunks_is_read_by_its_whole_name() -> None:
    facts = DiffFacts.of(HUNKLESS)
    assert facts.paths == {"tools b/vendor/blob.bin", "tools b/vendor/empty.py", "x b/run.sh"}
    assert facts.fresh == {"tools b/vendor/blob.bin", "tools b/vendor/empty.py"}
    assert not facts.unsure


@pytest.mark.parametrize(("file", "line", "confirmed"), [
    ("tools b/vendor/blob.bin", 1, False),  # a new file
    ("tools b/vendor/empty.py", 1, False),  # a new file
    ("x b/run.sh", 3, True),                # only its mode changed
])
def test_a_new_file_with_no_hunks_confirms_nothing(file: str, line: int, confirmed: bool) -> None:
    assert DiffFacts.of(HUNKLESS).confirms_pre_existing(file, line) is confirmed


def test_unquoted_names_that_differ_confirm_nothing_outside_the_diff() -> None:
    facts = DiffFacts.of("diff --git a/x b/y.py b/z b/y.py\nold mode 100644\nnew mode 100755\n" + DIFF)
    assert facts.unsure
    assert not facts.confirms_pre_existing("x b/y.py", 1)
    assert not facts.confirms_pre_existing("untouched.py", 5)
