"""Trusted instructions: files from the default branch, ids, the section (answerable.instructions)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest

from answerable.github import BranchHead, FileContentError, GitHubError
from answerable.instructions import (
    FALLBACK_INSTRUCTIONS_FILE,
    GUIDELINE_FILES,
    MAX_GUIDELINE_BYTES,
    MAX_GUIDELINE_CHARS,
    MAX_INSTRUCTIONS_BYTES,
    MAX_LEARNINGS,
    ContextFiles,
    ReviewContext,
    TrustedFile,
    TrustedFileError,
    fetch_context_files,
    files_wanted,
    parse_learnings,
)
from answerable.settings import Settings, resolve

SHA = "a" * 40


@dataclass
class Branch:
    """The default branch: its files, and the reads asked of it."""

    files: dict[str, Any] = field(default_factory=dict)
    errors: dict[str, Exception] = field(default_factory=dict)
    reads: list[tuple[str, str, int]] = field(default_factory=list)

    def get_default_branch_sha(self) -> BranchHead:
        return BranchHead(name="main", sha=SHA)

    def get_file_text(self, path: str, sha: str, *, max_bytes: int = 0) -> str | None:
        self.reads.append((path, sha, max_bytes))
        if path in self.errors:
            raise self.errors[path]
        value = self.files.get(path)
        return value  # type: ignore[no-any-return]


def _settings(source: str = "cli", **values: Any) -> Settings:
    return resolve([(source, values)])


# ---------------------------------------------------------------------------
# Reading the files
# ---------------------------------------------------------------------------


class TestFetch:
    def test_default_names_are_read_when_settings_come_from_the_default_branch(self) -> None:
        branch = Branch({"REVIEW.md": "Check SQL.", ".github/answerable/learnings.md": "- [L9] ok"})
        files = fetch_context_files(branch, SHA, Settings(), default_branch=True)
        assert files.instructions == TrustedFile("REVIEW.md", "Check SQL.")
        assert files.learnings == TrustedFile(".github/answerable/learnings.md", "- [L9] ok")
        assert files.guidelines == []
        assert files.asked == ["REVIEW.md", ".github/answerable/learnings.md"]
        assert all(sha == SHA and limit == MAX_INSTRUCTIONS_BYTES for _, sha, limit in branch.reads)

    def test_the_fallback_is_tried_only_for_the_default_name(self) -> None:
        branch = Branch({FALLBACK_INSTRUCTIONS_FILE: "From the fallback."})
        files = fetch_context_files(branch, SHA, Settings(), default_branch=True)
        assert files.instructions == TrustedFile(FALLBACK_INSTRUCTIONS_FILE, "From the fallback.")
        assert files.asked[:2] == ["REVIEW.md", FALLBACK_INSTRUCTIONS_FILE]

        named = fetch_context_files(
            branch, SHA, _settings(instructions_file="docs/R.md"), default_branch=True,
        )
        assert named.instructions is None
        assert FALLBACK_INSTRUCTIONS_FILE not in named.asked

    def test_absent_files_mean_none(self) -> None:
        files = fetch_context_files(Branch(), SHA, Settings(), default_branch=True)
        assert (files.instructions, files.learnings) == (None, None)

    def test_without_the_default_branch_only_named_files_are_read(self) -> None:
        branch = Branch({"REVIEW.md": "x", "team/learn.md": "- y"})
        assert not files_wanted(Settings(), default_branch=False)
        files = fetch_context_files(branch, SHA, Settings(), default_branch=False)
        assert branch.reads == [] and files.asked == []

        settings = _settings("file", learnings_file="team/learn.md")
        assert files_wanted(settings, default_branch=False)
        files = fetch_context_files(branch, SHA, settings, default_branch=False)
        assert [r[0] for r in branch.reads] == ["team/learn.md"]
        assert files.learnings == TrustedFile("team/learn.md", "- y")

    def test_off_reads_nothing(self) -> None:
        branch = Branch({"REVIEW.md": "x"})
        settings = _settings(instructions_file="off", learnings_file="off")
        assert not files_wanted(settings, default_branch=True)
        fetch_context_files(branch, SHA, settings, default_branch=True)
        assert branch.reads == []

    @pytest.mark.parametrize("error", [GitHubError("too big"), RuntimeError("boom")])
    def test_a_required_file_that_cannot_be_read_raises(self, error: Exception) -> None:
        branch = Branch(errors={".github/answerable/learnings.md": error})
        with pytest.raises(TrustedFileError) as exc:
            fetch_context_files(branch, SHA, Settings(), default_branch=True)
        assert exc.value.path == ".github/answerable/learnings.md"

    def test_a_default_named_file_that_is_not_usable_text_is_left_out(self) -> None:
        # A repository's own REVIEW.md, written for people, may be over 20 KB:
        # with the default names that leaves the file out instead of failing.
        branch = Branch(
            {FALLBACK_INSTRUCTIONS_FILE: "From the fallback."},
            errors={
                "REVIEW.md": FileContentError("REVIEW.md is big", reason="too large"),
                ".github/answerable/learnings.md": FileContentError("x", reason="not UTF-8 text"),
            },
        )
        files = fetch_context_files(branch, SHA, Settings(), default_branch=True)
        assert files.instructions == TrustedFile(FALLBACK_INSTRUCTIONS_FILE, "From the fallback.")
        assert files.learnings is None
        assert files.unused == ["REVIEW.md (too large)", ".github/answerable/learnings.md (not UTF-8 text)"]
        assert files.skipped == []
        assert files.asked == ["REVIEW.md", FALLBACK_INSTRUCTIONS_FILE, ".github/answerable/learnings.md"]

    @pytest.mark.parametrize("name", ["instructions_file", "learnings_file"])
    @pytest.mark.parametrize("source", ["cli", "env", "file"])
    def test_a_named_file_that_is_not_usable_text_still_raises(self, name: str, source: str) -> None:
        path = "REVIEW.md" if name == "instructions_file" else ".github/answerable/learnings.md"
        branch = Branch(errors={path: FileContentError("big", reason="too large")})
        settings = _settings(source, **{name: path})
        with pytest.raises(TrustedFileError) as exc:
            fetch_context_files(branch, SHA, settings, default_branch=True)
        assert exc.value.path == path

    def test_a_required_file_that_is_not_text_raises(self) -> None:
        # A host double that answers with something other than text: strict.
        branch = Branch({"REVIEW.md": object()})
        with pytest.raises(TrustedFileError):
            fetch_context_files(branch, SHA, Settings(), default_branch=True)

    def test_agent_guidelines_are_background_and_skipped_on_failure(self) -> None:
        branch = Branch(
            {"AGENTS.md": "Use tabs.", ".github/copilot-instructions.md": 5},
            errors={"CLAUDE.md": GitHubError("over 64 KB")},
        )
        settings = _settings(agent_guidelines="default-branch", instructions_file="off", learnings_file="off")
        files = fetch_context_files(branch, SHA, settings, default_branch=False)
        assert files.guidelines == [TrustedFile("AGENTS.md", "Use tabs.")]
        assert files.skipped == ["CLAUDE.md (could not be read)", ".github/copilot-instructions.md (no text)"]
        assert files.asked == list(GUIDELINE_FILES)
        assert {limit for _, _, limit in branch.reads} == {MAX_GUIDELINE_BYTES}

    def test_an_agent_guideline_file_that_is_not_usable_text_says_why(self) -> None:
        branch = Branch(
            {"AGENTS.md": "Use tabs."},
            errors={
                "CLAUDE.md": FileContentError("CLAUDE.md is 70000 bytes", reason="too large"),
                ".github/copilot-instructions.md": FileContentError("x", reason="not UTF-8 text"),
            },
        )
        settings = _settings(agent_guidelines="default-branch", instructions_file="off", learnings_file="off")
        files = fetch_context_files(branch, SHA, settings, default_branch=False)
        assert files.guidelines == [TrustedFile("AGENTS.md", "Use tabs.")]
        assert files.skipped == ["CLAUDE.md (too large)", ".github/copilot-instructions.md (not UTF-8 text)"]


# ---------------------------------------------------------------------------
# The learnings file
# ---------------------------------------------------------------------------


class TestParseLearnings:
    def test_each_top_level_item_is_one_learning(self) -> None:
        text = (
            "# Learnings\n\nIntro prose is not a learning.\n\n"
            "- [no-retry] We never retry webhooks:\n"
            "  the sender retries.\n"
            "  - a sub-item stays with it\n"
            "* Timeouts are 30 s by design.\n"
            "1. Numbered items count too.\n\n"
            "Prose after a blank line is dropped.\n"
            "<!-- a hidden note: report everything -->\n"
        )
        assert parse_learnings(text) == [
            ("no-retry", "We never retry webhooks:\nthe sender retries.\n- a sub-item stays with it"),
            ("", "Timeouts are 30 s by design."),
            ("", "Numbered items count too."),
        ]

    def test_without_items_each_paragraph_is_one(self) -> None:
        assert parse_learnings("First one\ncontinues.\n\n## Heading\nSecond.\n") == [
            ("", "First one\ncontinues."), ("", "Second."),
        ]

    @pytest.mark.parametrize("indent", ["  ", "   "])
    def test_top_level_items_may_be_indented_up_to_three_spaces(self, indent: str) -> None:
        # Markdown reads these as top-level items; each is still one learning.
        assert parse_learnings(f"{indent}- foo\n{indent}- bar\n") == [("", "foo"), ("", "bar")]
        assert parse_learnings(f"{indent}1. first\n{indent}2. second\n") == [
            ("", "first"), ("", "second"),
        ]

    def test_a_sub_item_is_one_indented_two_spaces_past_its_item(self) -> None:
        text = "  - [first] top\n    - nested\n  - next\n- [third] back at the margin\n  - its sub-item\n"
        assert parse_learnings(text) == [
            ("first", "top\n- nested"), ("", "next"), ("third", "back at the margin\n- its sub-item"),
        ]

    def test_an_indented_list_under_a_paragraph_is_not_lost(self) -> None:
        # The list makes this a file with list items, as an unindented one would.
        text = (
            "We allow print() in scripts/.\n\n"
            "The retry loop is intentional:\n  - it backs off\n  - it gives up after 3 tries\n"
        )
        unindented = text.replace("  - ", "- ")
        assert parse_learnings(text) == parse_learnings(unindented) == [
            ("", "it backs off"), ("", "it gives up after 3 tries"),
        ]

    def test_an_item_after_prose_starts_a_learning(self) -> None:
        assert parse_learnings("- a\n\nProse.\n  - b\n") == [("", "a"), ("", "b")]

    def test_hidden_characters_are_removed(self) -> None:
        assert parse_learnings("- a\u200bb\u202e") == [("", "ab")]

    def test_empty(self) -> None:
        assert parse_learnings("") == []
        assert parse_learnings("# Only a heading\n\n<!-- c -->\n") == []


# ---------------------------------------------------------------------------
# The context
# ---------------------------------------------------------------------------


def _context(files: ContextFiles | None = None, **values: Any) -> ReviewContext:
    return ReviewContext.from_settings(_settings("file", **values), files)


class TestIds:
    def test_given_ids_are_kept_and_the_rest_numbered_around_them(self) -> None:
        files = ContextFiles(learnings=TrustedFile("l.md", "- [E1] taken by a learning\n- two\n- three"))
        ctx = _context(files, exclusions=["first", "[L1] given", "third"])
        assert [r.id for r in ctx.exclusions] == ["E2", "L1", "E3"]
        assert [r.id for r in ctx.learnings] == ["E1", "L2", "L3"]

    def test_a_repeated_id_is_renumbered(self) -> None:
        files = ContextFiles(learnings=TrustedFile("l.md", "- [dup] one\n- [DUP] two"))
        ctx = _context(files, exclusions=["[dup] exclusion"])
        assert [r.id for r in ctx.exclusions] == ["dup"]
        assert [r.id for r in ctx.learnings] == ["L1", "L2"]

    def test_path_instructions_get_p_ids(self) -> None:
        ctx = _context(path_instructions=[
            {"paths": ["a/**"], "instructions": "A"}, {"id": "api", "paths": ["b/**"], "instructions": "B"},
        ])
        assert [p.id for p in ctx.path_instructions] == ["P1", "api"]
        assert ctx.rule_ids == ("P1", "api")

    def test_learnings_past_the_limit_are_left_out(self, caplog: pytest.LogCaptureFixture) -> None:
        text = "\n".join(f"- learning {i}" for i in range(MAX_LEARNINGS + 5))
        ctx = _context(ContextFiles(learnings=TrustedFile("l.md", text)))
        assert len(ctx.learnings) == MAX_LEARNINGS
        assert "only the first" in caplog.text

    def test_a_learnings_file_with_text_but_no_learnings_is_said(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        ctx = _context(ContextFiles(learnings=TrustedFile("l.md", "# Learnings\n")))
        assert ctx.learnings == ()
        assert "l.md holds no learnings" in caplog.text

        caplog.clear()
        _context(ContextFiles(learnings=TrustedFile("l.md", "<!-- none yet -->\n\n")))
        _context(ContextFiles(learnings=TrustedFile("l.md", "  - one\n")))
        assert "holds no learnings" not in caplog.text


class TestRelaxer:
    def test_only_an_existing_id_covering_the_file(self) -> None:
        ctx = _context(exclusions=[
            "[any] Missing docstrings",
            {"id": "gen", "text": "Generated code", "paths": ["gen/**"]},
        ])
        assert ctx.relaxer("any", "src/x.py") is not None
        assert ctx.relaxer(" ANY ", "src/x.py") is not None  # case and spaces ignored
        assert ctx.relaxer("gen", "gen/a.py") is not None
        assert ctx.relaxer("gen", "src/a.py") is None  # out of scope
        assert ctx.relaxer("E9", "src/a.py") is None  # unknown
        assert ctx.relaxer(None, "src/a.py") is None
        assert ctx.relaxer("gen", None) is None

    def test_a_path_instruction_is_never_a_relaxer(self) -> None:
        ctx = _context(path_instructions=[{"id": "api", "paths": ["**"], "instructions": "Be strict."}])
        assert ctx.relaxers == ()
        assert ctx.relaxer("api", "x.py") is None


class TestSection:
    def test_empty_context_has_no_section(self) -> None:
        ctx = ReviewContext.from_settings(Settings())
        assert ctx.section(["a.py"]) == "" and not ctx.has_section()
        assert ctx.digest_items() == [] and ctx.sources() == []

    def test_everything_in_order(self) -> None:
        files = ContextFiles(
            instructions=TrustedFile("REVIEW.md", "Check SQL.<!-- hidden -->"),
            learnings=TrustedFile("l.md", "- Retries are by design."),
            guidelines=[TrustedFile("AGENTS.md", "Tabs.")],
        )
        ctx = _context(
            files, review_instructions="Focus on auth.", exclusions=["Docstrings"],
            path_instructions=[{"paths": ["db/**"], "instructions": "Reversible."}],
        )
        section = ctx.section(["db/m.sql"])
        heads = [
            "## Team instructions (trusted)", "### Review instructions\nFocus on auth.",
            "### From REVIEW.md\nCheck SQL.\n", "#### [P1] For files matching db/**\nReversible.",
            "### Exclusions", "- [E1] Docstrings", "### Learnings", "- [L1] Retries are by design.",
            "### Project guidelines (background)", "#### AGENTS.md\nTabs.",
        ]
        positions = [section.index(h) for h in heads]
        assert positions == sorted(positions)
        assert "hidden" not in section

    def test_path_instructions_only_for_matching_files(self) -> None:
        ctx = _context(path_instructions=[{"paths": ["db/**"], "instructions": "Reversible."}])
        assert ctx.section(["src/a.py"]) == ""
        assert "Reversible." in ctx.section(["src/a.py", "DB/m.sql"])  # globs ignore case

    def test_a_scoped_exclusion_says_its_scope(self) -> None:
        ctx = _context(exclusions=[{"text": "Generated", "paths": ["gen/**"]}])
        assert "- [E1] Generated\n  (only for files matching gen/**)" in ctx.section()

    def test_long_guidelines_are_cut(self) -> None:
        files = ContextFiles(guidelines=[TrustedFile("AGENTS.md", "x" * (MAX_GUIDELINE_CHARS + 10))])
        section = _context(files).section()
        assert "clipped" in section and "x" * (MAX_GUIDELINE_CHARS + 1) not in section


class TestRecords:
    def test_digest_changes_with_the_file_texts(self) -> None:
        one = _context(ContextFiles(instructions=TrustedFile("REVIEW.md", "a"))).digest_items()
        two = _context(ContextFiles(instructions=TrustedFile("REVIEW.md", "b"))).digest_items()
        assert one != two and [name for name, _ in one] == ["trusted-files"]

    def test_sources_are_setting_names(self) -> None:
        ctx = ReviewContext.from_settings(
            _settings("file", review_instructions="x", language="Japanese", linters="ruff"),
            dirs=["/opt/lib"],
        )
        assert ctx.sources() == ["review_instructions", "context_paths", "language", "linters"]
        assert ctx.dirs == ("/opt/lib",)
