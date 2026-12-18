"""The workflow examples in README.md and docs/REFERENCE.md, and what they say.

The YAML blocks are read without a YAML library: each check reads only the
lines it needs.
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import Any

import pytest
from test_action import _input_block, _run

ROOT = Path(__file__).resolve().parent.parent
DOCS = {name: (ROOT / name).read_text(encoding="utf-8") for name in ("README.md", "docs/REFERENCE.md")}


def _yaml_blocks(text: str) -> list[str]:
    return re.findall(r"^```ya?ml\n(.*?)^```$", text, re.MULTILINE | re.DOTALL)


def _all_yaml_blocks() -> list[tuple[str, int, str]]:
    return [(name, n, block) for name, text in DOCS.items() for n, block in enumerate(_yaml_blocks(text))]


def _plain_scalar_problem(value: str) -> str | None:
    """Why the YAML value *value*, as written after ``key: ``, does not parse; ``None`` if it does.

    Only plain (unquoted) scalars are checked. One can't start with ``@``,
    a backtick or ``%``, can't hold ``": "`` or end with ``:``, and the text
    after ``" #"`` is a comment.
    """
    if not value or value[0] in "'\"[{|>&*!#":
        return None
    if value[0] in "@`%":
        return f"a plain scalar can't start with {value[0]!r}; quote it"
    text = value.split(" #", 1)[0].rstrip()
    if ": " in text or text.endswith(":"):
        return "a plain scalar can't hold ': ' or end with ':'; quote it or use a block scalar"
    return None


_KEY_LINE = re.compile(r"^(?P<indent> *)(?P<item>(?:- +)*)(?P<key>[A-Za-z_][\w.-]*):(?:[ \t]+(?P<value>.*))?$")


def _yaml_problems(block: str) -> list[str]:
    """What keeps the YAML *block* from parsing, as far as its ``key: value`` lines show."""
    problems: list[str] = []
    scalar_indent: int | None = None  # the key's indent while inside its block scalar
    for number, line in enumerate(block.splitlines(), 1):
        indent = len(line) - len(line.lstrip(" "))
        if scalar_indent is not None:
            if not line.strip() or indent > scalar_indent:
                continue
            scalar_indent = None
        if line[indent:indent + 1] == "\t":
            problems.append(f"line {number}: a tab in the indentation")
        match = _KEY_LINE.match(line)
        if not match:
            continue
        value = (match.group("value") or "").strip()
        if re.fullmatch(r"[|>][-+0-9]*", value.split(" #", 1)[0].strip()):
            scalar_indent = len(match.group("indent")) + len(match.group("item"))
            continue
        problem = _plain_scalar_problem(value)
        if problem:
            problems.append(f"line {number}: {line.strip()!r}: {problem}")
    return problems


class TestYamlExamples:
    @pytest.mark.parametrize(("doc", "index", "block"), _all_yaml_blocks(),
                             ids=[f"{d}#{i}" for d, i, _ in _all_yaml_blocks()])
    def test_parses(self, doc: str, index: int, block: str) -> None:
        # GitHub rejects a workflow that does not parse, and runs none of it.
        assert _yaml_problems(block) == []

    def test_the_check_finds_a_colon_in_a_plain_scalar(self) -> None:
        bad = '      - if: always()\n        run: echo "Answerable: $RESULT"\n'
        assert len(_yaml_problems(bad)) == 1
        good = (
            "      - run: |\n          echo \"Answerable: $RESULT\"\n"
            "        name: 'a: b'\n        if: ${{ always() }}\n"
        )
        assert _yaml_problems(good) == []


SHA = "a" * 40


def _evaluate(template: str, context: dict[str, Any]) -> str:
    """*template* with each ``${{ }}`` expression replaced as GitHub would.

    Only context paths, string literals and ``||`` are understood: anything
    else fails the test, so an example that uses more is not misread.
    """

    def lookup(path: str) -> Any:
        value: Any = context
        for part in path.split("."):
            value = value.get(part) if isinstance(value, dict) else None
        return value

    def one(match: re.Match[str]) -> str:
        value: Any = None
        for operand in (o.strip() for o in match.group(1).split("||")):
            if re.fullmatch(r"'[^']*'", operand):
                value = operand[1:-1]
            elif re.fullmatch(r"[A-Za-z_][\w-]*(?:\.[A-Za-z_][\w-]*)*", operand):
                value = lookup(operand)
            else:
                raise AssertionError(f"expression not supported by this test: {match.group(1)!r}")
            if value:
                break
        return "" if value is None else str(value)

    return re.sub(r"\$\{\{\s*(.*?)\s*\}\}", one, template)


def _concurrency_groups() -> list[str]:
    groups = []
    for _, _, block in _all_yaml_blocks():
        lines = block.splitlines()
        for i, line in enumerate(lines):
            if line.strip() == "concurrency:":
                indent = len(line) - len(line.lstrip())
                for inner in lines[i + 1:]:
                    if inner.strip() and len(inner) - len(inner.lstrip()) <= indent:
                        break
                    if inner.strip().startswith("group:"):
                        groups.append(inner.split("group:", 1)[1].strip())
    return groups


def _pull_request(number: int) -> dict[str, Any]:
    return {"github": {
        "event_name": "pull_request", "ref": f"refs/pull/{number}/merge",
        "event": {"pull_request": {"number": number}},
    }}


def _queue_entry(number: int) -> dict[str, Any]:
    ref = f"refs/heads/gh-readonly-queue/main/pr-{number}-{SHA}"
    # A merge_group payload has no pull_request object.
    return {"github": {"event_name": "merge_group", "ref": ref, "event": {"merge_group": {"head_ref": ref}}}}


class TestConcurrencyRecipe:
    def test_there_is_one(self) -> None:
        assert _concurrency_groups()

    @pytest.mark.parametrize("group", _concurrency_groups())
    def test_a_push_cancels_only_its_own_pull_requests_review(self, group: str) -> None:
        assert _evaluate(group, _pull_request(1)) == _evaluate(group, _pull_request(1))
        assert _evaluate(group, _pull_request(1)) != _evaluate(group, _pull_request(2))

    @pytest.mark.parametrize("group", _concurrency_groups())
    def test_merge_queue_entries_never_share_a_group(self, group: str) -> None:
        # The merge queue recipe adds merge_group to the same workflow, and
        # the queue runs its entries at the same time: a shared group would
        # cancel one entry's required check.
        queue = {_evaluate(group, _queue_entry(n)) for n in (1, 2)}
        assert len(queue) == 2
        assert queue.isdisjoint({_evaluate(group, _pull_request(n)) for n in (1, 2)})


def _paragraph(text: str, start: str) -> str:
    """The paragraph of *text* that starts with *start*, on one line."""
    begin = text.index(start)
    end = text.find("\n\n", begin)
    return " ".join(text[begin: end if end >= 0 else len(text)].split())


class TestRequiredChecks:
    def test_the_jobs_the_review_needs_are_required_too(self) -> None:
        # A job whose `needs` failed is skipped, a skipped job passes a
        # required check, and the replies job then passes with no review.
        readme = DOCS["README.md"]
        assert any(re.search(r"^  review:\n(?:    .*\n)*?    needs: ", block, re.MULTILINE)
                   for block in _yaml_blocks(readme))
        assert "every job `review` needs" in _paragraph(readme, "**Make the checks required.**")
        assert "required check" in _paragraph(readme, "**Review only once CI passes.**")


def _sentences(text: str) -> list[str]:
    """The sentences of *text*'s prose, leaving out fenced code blocks."""
    prose = re.sub(r"^```.*?^```$", "", text, flags=re.MULTILINE | re.DOTALL)
    return [s for s in re.split(r"(?<=[.;])\s+", " ".join(prose.split())) if s]


class TestSarifUpload:
    def test_every_doc_names_both_permissions(self) -> None:
        # upload-sarif needs actions: read in a private repository, and a job
        # that names any permission gets none it leaves out.
        for name, text in DOCS.items():
            for sentence in _sentences(text):
                if "`security-events: write`" in sentence:
                    assert "`actions: read` in a private repository" in sentence, (name, sentence)


def _section(text: str, heading: str) -> str:
    """The body of the Markdown section *heading*, up to the next heading of any level."""
    start = text.index(f"\n{heading}\n") + len(heading) + 2
    end = re.compile(r"^#{1,6} ", re.MULTILINE).search(text, start)
    return text[start: end.start() if end else len(text)]


class TestIncompleteReview:
    @pytest.mark.parametrize(("heading", "start"), [
        ("### What the review covered", ""),
        ("## Models, effort and caps", "In the last three"),
    ])
    def test_says_when_it_fails_the_run(self, heading: str, start: str) -> None:
        # An incomplete review fails the run with fail-on-incomplete (cli._exit_inputs).
        text = _section(DOCS["docs/REFERENCE.md"], heading)
        if start:
            text = _paragraph(text, start)
        failing = [s for s in _sentences(text) if re.search(r"\bfail", s)]
        assert failing
        for sentence in failing:
            assert "`fail-on-incomplete: true`" in sentence, sentence


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
class TestTranscriptExample:
    def _block(self) -> str:
        blocks = _yaml_blocks(_section(DOCS["docs/REFERENCE.md"], "### Session transcripts"))
        assert len(blocks) == 1
        return blocks[0]

    def _step_inputs(self, block: str) -> dict[str, str]:
        """The ``with:`` of the example's Answerable step."""
        lines = block.splitlines()
        start = next(i for i, line in enumerate(lines) if "uses: thomas-sodon/answerable-ai-review@" in line)
        indent = len(lines[start]) - len(lines[start].lstrip(" -"))
        inputs: dict[str, str] = {}
        inside = False
        for line in lines[start + 1:]:
            if not line.strip():
                continue
            depth = len(line) - len(line.lstrip(" "))
            if depth < indent:  # the next step
                break
            if depth == indent:
                inside = line.strip() == "with:"
            elif inside:
                key, value = line.strip().split(":", 1)
                inputs[key] = value.strip()
        return inputs

    def test_runs_on_the_event_it_uploads_for(self, tmp_path: Path) -> None:
        block = self._block()
        assert "workflow_dispatch" in block
        context = {
            "github": {"event_name": "workflow_dispatch", "event": {"inputs": {"pr-number": "5"}}},
            "inputs": {"pr-number": "5"},
            "secrets": {"ANTHROPIC_API_KEY": "k"},
            "runner": {"temp": str(tmp_path)},
        }
        given = {k: _evaluate(v, context) for k, v in self._step_inputs(block).items()}
        default_pr = re.search(r"default: (.*)", _input_block("pr-number"))
        assert default_pr
        # A workflow_dispatch event names no pull request, so the default is empty.
        pr = given.get("pr-number", _evaluate(default_pr.group(1), context))
        code, args, out = _run(
            tmp_path, env={"GITHUB_EVENT_NAME": "workflow_dispatch"},
            pr=pr, mode=given.get("mode", "review"),
            debug_transcript_dir=given["debug-transcript-dir"],
        )
        assert code == 0, out
        assert args[:4] == ["--repo", "o/r", "--pr", "5"]
        upload = re.search(r"uses: actions/upload-artifact@\S+\n(?:\s+.*\n)*?\s+path: (.*)", block)
        assert upload and _evaluate(upload.group(1), context) == given["debug-transcript-dir"]


class TestTamperCheckDocs:
    """What ``tamper-check`` notices, said the same everywhere (answerable.trust.find_tampering)."""

    def _descriptions(self) -> dict[str, str]:
        from answerable.settings import SPECS

        flat = {name: " ".join(text.split()) for name, text in DOCS.items()}
        flat["action.yml"] = " ".join(_input_block("tamper-check").split())
        flat["--help"] = next(s.help for s in SPECS if s.name == "tamper_check")
        return flat

    def test_none_says_every_deleted_comment_is_noticed(self) -> None:
        for where, text in self._descriptions().items():
            for claim in ("edits or deletes Answerable's comments", "edited or deleted Answerable's"):
                assert claim not in text, where

    def test_each_says_a_deleted_reply_is_not_noticed(self) -> None:
        for where, text in self._descriptions().items():
            assert "deleted reply on a thread is not noticed" in text or "deleted reply is not noticed" in text, where


class TestSettingsFileExample:
    """The settings-file example in docs/REFERENCE.md shows the defaults, so a
    team that copies it gets the run it had without one."""

    @staticmethod
    def _example() -> str:
        blocks = re.findall(r"^```toml\n(.*?)^```$", DOCS["docs/REFERENCE.md"], re.MULTILINE | re.DOTALL)
        (example,) = [b for b in blocks if "max_diff_chars" in b and "session_timeout_minutes" in b]
        return example

    @staticmethod
    def _read(layers: list[tuple[str, Any]]) -> Any:
        from answerable.github import FileContentError
        from answerable.instructions import fetch_context_files
        from answerable.settings import resolve

        class Host:
            def get_file_text(self, path: str, sha: str, max_bytes: int) -> str | None:
                if path == "REVIEW.md":
                    raise FileContentError(f"{path} is too large", reason="too large")
                return "Every migration must be reversible." if path == ".github/answerable/REVIEW.md" else None

        return fetch_context_files(Host(), "sha", resolve(layers), default_branch=True)

    def test_copying_it_reads_the_instructions_files_as_with_none(self) -> None:
        # A REVIEW.md written for people is left out and the fallback read,
        # rather than the run stopping because the example named the file.
        import tomllib

        from answerable.settings import values_from_file

        values = values_from_file(tomllib.loads(self._example())["review"])
        without, copied = self._read([]), self._read([("file", values)])
        assert copied.instructions is not None and without.instructions is not None
        assert copied.instructions.path == without.instructions.path == ".github/answerable/REVIEW.md"
        assert (copied.asked, copied.unused) == (without.asked, without.unused)


class TestWhatHoldsAFindingBackDocs:
    """What may keep a finding from being posted (PRReviewer._holds_finding),
    never said more broadly than the code does."""

    @pytest.mark.parametrize("claim", [
        # A bug that repeats a summary, a comment or someone else's open thread is posted.
        "and drops any finding that repeats one",
        # Answerable's Additional findings lines and push-access people's feedback hold too.
        "Only Answerable's own threads, an issue Answerable or a person with push access opened",
        # A blocking nit that repeats someone else's resolved thread is posted.
        "Nits and suggestions that repeat a resolved thread are plain duplicates",
        # A repeat with the thread's own title more than 5 lines from a thread
        # that is not outdated is posted too (PRReviewer._at_place).
        "somewhere else in the file (further than 5 lines, with another title)",
        # Only one found again at an outdated thread's place: its line is the
        # one its comment was made on, so a reworded repeat whose code moved
        # more than 5 lines is posted.
        "A nit or suggestion found again on the reviewer's own outdated open thread",
    ])
    def test_no_doc_says(self, claim: str) -> None:
        for name, text in DOCS.items():
            assert claim not in " ".join(text.split()), name


def _readme_bullet(start: str) -> str:
    """The README's bullet that starts with *start*, on one line."""
    readme = " ".join(DOCS["README.md"].split())
    bullet = readme[readme.index(start):]
    return bullet[:bullet.index(" - ", len(start))]


class TestTrackingDocs:
    """What keeps the reviewer's resolved thread shut, and which issue tracks
    a finding, as the code has it since 0.3.0 was merged in."""

    def test_the_readme_says_whose_tracked_in_keeps_a_resolved_thread_shut(self) -> None:
        # Rule (b') (PRReviewer._tracked_by_writer, X2): someone else who can
        # answer, not the PR's author, edited by nobody else, after the
        # reviewer's latest "defect persists" reply. The PR author's link is
        # reopened over (tests/test_hold_audit.py, TestTrackedInReplyHold).
        bullet = _readme_bullet("- **De-duplicate:**")
        (sentence,) = [s for s in _sentences(bullet) if "unresolves its own resolved thread" in s]
        for part in (
            "someone else who can answer (not the PR's author)", "nobody else edited",
            "after Answerable's latest *defect persists* reply there", "(docs/REFERENCE.md#issue-links)",
        ):
            assert part in sentence, sentence

    def test_the_reopen_rule_in_the_reference_says_whose_link_holds(self) -> None:
        dedupe = " ".join(_section(DOCS["docs/REFERENCE.md"], "## Dedupe against existing feedback").split())
        bullet = dedupe[dedupe.index("- **A bug that repeats one of the reviewer's own resolved threads**"):]
        assert (
            "a `tracked in` reply by someone else who can answer, not the pull request's author, that "
            "nobody else edited, posted after the reviewer's latest *defect persists* reply"
        ) in bullet, bullet

    @pytest.mark.parametrize("title, path", [("Typo", "a.py"), ("Race in cache", "cache.py")])
    def test_the_upgrade_notes_name_the_title_words_a_persons_issue_needs(self, title: str, path: str) -> None:
        # 0.3.0's matcher (_issue_names) took such an issue; the merged one
        # also needs two words of the title beyond its path's (_issue_matches).
        from answerable.review import PRReviewer, ReviewFinding

        finding = ReviewFinding(file=path, line=1, severity="bug", title=title, description="d", fix_plan="f")
        issue = {"title": f"AI Review: {title}", "body": f"Seen in {path}.", "labels": [{"name": "ai-review"}]}
        assert PRReviewer._issue_names(finding, issue)
        assert not PRReviewer._issue_matches(finding, issue)
        upgrade = " ".join(_section(DOCS["docs/REFERENCE.md"], "### From 0.3.0: fewer things hold a finding back").split())
        item = upgrade[upgrade.index("- **Tracking issues need who opened them.**"):]
        item = item[:item.index(" - ", 2)]
        assert "An issue a person opened must also hold two words of the finding's title" in item, item
        assert "*Typo*, or *Race in cache* in `cache.py`" in item, item
        assert "can be tracked only by an issue the reviewer opened for it" in item, item

    def test_every_summary_of_the_issue_rule_names_the_title_words(self) -> None:
        readme = _readme_bullet("- **De-duplicate:**")
        assert (
            "it names the file and has the same title, and, when a person opened it, holds two words "
            "of that title that aren't words of the file's path"
        ) in readme, readme
        rules = " ".join(_section(DOCS["docs/REFERENCE.md"], "## De-duplication rules").split())
        first = rules[rules.index("- a finding is dropped when an open GitHub issue tracks it"):]
        first = first[:first.index(" - ", 2)]
        assert "when a person opened it, holds two words of its title that aren't words of the file's path" in first

    def test_the_disputed_threads_table_says_what_a_resolve_does_under_has_reply(self) -> None:
        # Under has-reply a resolve also needs a stated answer, and the
        # "Dispute not accepted" reply no longer offers to resolve (policy).
        from answerable.policy import GatePolicy

        assert "resolve the thread" in GatePolicy().rejected_reply("r")
        assert "resolve the thread to overrule" not in GatePolicy(resolvers="has-reply").rejected_reply("r")
        section = _section(DOCS["docs/REFERENCE.md"], "### Disputed threads")
        (row,) = [line for line in section.splitlines() if line.startswith("| Is contradicted by the code |")]
        assert (
            "fails until someone answers again or, under the default [`resolvers: can-answer`](#gate-policy), "
            "resolves the thread (under `has-reply` a resolve also needs a new answer)"
        ) in row, row

    @pytest.mark.parametrize("claim", [
        "or a `tracked in` reply by someone who can answer, keeps it shut",
        "or a `tracked in` reply by someone who can answer posted after",
        "the reply check fails until someone answers again or resolves the thread",
    ])
    def test_no_doc_says(self, claim: str) -> None:
        for name, text in DOCS.items():
            assert claim not in " ".join(text.split()), name


def _upgrade_item(start: str) -> tuple[str, str]:
    """The From 0.3.0 upgrade notes' item that starts with *start*, on one
    line, and which of its two lists holds it: ``"red"`` for *Pull requests
    can turn red where 0.3.0 passed them*, ``"wider"`` for *new or wider*."""
    upgrade = " ".join(_section(DOCS["docs/REFERENCE.md"], "### From 0.3.0: fewer things hold a finding back").split())
    wider = upgrade.index("And some things are new or wider:")
    at = upgrade.index(start)
    item = upgrade[at:]
    end = item.find(" - ", 2)
    return item[:end if end > 0 else len(item)], "red" if at < wider else "wider"


class TestOutsiderResolvedDisputeDocs:
    """A dispute on a thread someone who can't answer resolved is judged by
    the fix check as on the open thread (6aa5487); 0.3.0's
    ``_dispute_to_judge`` skipped every resolved thread, so the replies check
    passed where it now can fail."""

    @pytest.mark.parametrize("dispute", [
        "Disputed: x is checked two lines above.", "Not a bug: callers pass a list",
        "Could not prove this defect with a failing test.",
    ])
    def test_the_upgrade_notes_say_it_can_turn_a_pr_red(self, dispute: str) -> None:
        from test_disputes import WRONG, _host, _node, _shown, _why
        from test_disputes import _run as _review

        node = _node(("dev", dispute))
        node.update(isResolved=True, resolvedBy={"__typename": "User", "login": "pr-author"})
        host = _host(node)
        host.get_permission.side_effect = {"dev": "write", "pr-author": "read"}.__getitem__
        assert _why(host) is None  # passes before the review, as in 0.3.0
        _, posted, prompt = _review(host, WRONG)
        assert _shown(dispute) in prompt
        assert [t.thread_id for t in posted.rejected] == ["T1"]
        assert not node["isResolved"]
        assert _why(host) is not None
        item, where = _upgrade_item("- **A dispute on a thread someone who can't answer resolved is checked.**")
        assert where == "red", item
        for part in (
            "`disputed: <reason>`, `not a bug: <reason>` and so on, or *Could not prove this defect*",
            "the [dispute check](#disputed-threads) checks the reason as on the open thread "
            "(0.3.0 skipped resolved threads)",
            "*Dispute not accepted* and the thread is unresolved",
        ):
            assert part in item, item

    def test_a_resolve_by_someone_whose_lookup_fails_keeps_the_rejection_back_this_run(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        # m2-reg1-trust-2: the docs said a thread resolved by someone whose
        # lookup failed got the reply and stayed resolved.  The rejection's
        # re-check counts such a resolver, as 0.3.0 did (it judged no resolved
        # thread; X5 keeps the API-error value), so nothing is posted and the
        # thread is left resolved, also when a later lookup would read them
        # (ff915cb-api-error-r: the rejection used to go on top of their
        # resolve then, and the reply check passed over it).
        import logging

        from test_disputes import WRONG, _host, _node, _why
        from test_disputes import _run as _review

        from answerable.github import GitHubError

        calls: dict[str, int] = {}

        def permission(login: str, retry_reads: str | None) -> str:
            calls[login] = calls.get(login, 0) + 1
            if login == "late" and (retry_reads is None or calls[login] == 1):
                raise GitHubError("boom")
            return {"dev": "write", "late": retry_reads or "none"}.get(login, "none")

        section = " ".join(_section(DOCS["docs/REFERENCE.md"], "### Disputed threads").split())
        for retry_reads in (None, "write"):
            calls.clear()
            node = _node(("dev", "Disputed: x is checked two lines above."))
            host = _host(node)
            host.get_permission.side_effect = lambda login, r=retry_reads: permission(login, r)

            def resolve(node: dict[str, Any] = node) -> None:
                node.update(isResolved=True, resolvedBy={"__typename": "User", "login": "late"})

            with caplog.at_level(logging.INFO, logger="answerable"):
                caplog.clear()
                result, posted, _ = _review(host, WRONG, between=resolve)
            assert [e.thread.thread_id for e in result.rejected] == ["T1"]
            assert node["isResolved"] is True
            assert posted.rejected == []
            assert "the thread changed since" in caplog.text
            if retry_reads is not None:
                # Someone who can answer: their resolve answers the thread.
                host.get_permission.side_effect = {"dev": "write", "late": "write"}.__getitem__
                assert _why(host) is None
        assert "couldn't be read gets the reply and stays resolved" not in section
        assert (
            "An answer, reopen, link or resolve by someone whose permission couldn't be read keeps it from "
            "being posted, as in 0.3.0: they may be able to answer. The next run checks the thread again."
        ) in section
        assert "or a failed lookup): the reply check reads them" not in section

    def test_the_escalation_is_listed_as_new_and_only_for_could_not_prove(self) -> None:
        item, where = _upgrade_item(
            "- When someone who can't answer resolves the reviewer's own thread after someone who can answer "
            "replied *Could not prove this defect*",
        )
        assert where == "wider", item
        assert "escalated to an `ai-review` issue" in item, item
        assert "Dispute not accepted" not in item, item

    def test_the_upgrade_notes_say_an_unknown_reviewer_leaves_a_right_one_open(self) -> None:
        # With the reviewer's identity unread, a reason that holds up gets no
        # resolve: the thread is unresolved and left open with the reply, so
        # the reply check fails where it passed before the run.
        from test_disputes import RIGHT, _host, _node, _unknown, _why
        from test_disputes import _run as _review

        node = _node(("dev", "Disputed: x is checked two lines above."))
        node.update(isResolved=True, resolvedBy={"__typename": "User", "login": "pr-author"})
        host = _unknown(_host(node))
        host.get_permission.side_effect = {"dev": "write", "pr-author": "read"}.__getitem__
        assert _why(host) is None
        result, posted, _ = _review(host, RIGHT)
        assert ([e.thread.thread_id for e in result.fixed], posted.resolved) == (["T1"], [])
        assert not node["isResolved"]
        assert _why(host) is not None
        item, where = _upgrade_item("- **A dispute on a thread someone who can't answer resolved is checked.**")
        assert where == "red", item
        assert (
            "when the reviewer can't tell which account it posts as, the thread is unresolved and left open "
            "with that reply"
        ) in item, item
        section = " ".join(_section(DOCS["docs/REFERENCE.md"], "### Disputed threads").split())
        assert "the reviewer's own resolve (unless the reviewer's identity can't be read; see below)" in section

    def test_the_fix_check_candidates_name_the_resolved_dispute(self) -> None:
        section = " ".join(_section(DOCS["docs/REFERENCE.md"], "## Resolve fixed threads").split())
        assert (
            "A thread is a candidate when it is unresolved (or, for a [dispute to check](#disputed-threads), "
            "resolved by someone who can't answer while the dispute still stands), has no"
        ) in section


class TestPinnedInstallDocs:
    """What the action's install pins (action.yml, constraints.txt), never said
    more broadly than it is: the interpreter and its pip follow python-version."""

    @pytest.mark.parametrize("claim", [
        "a pinned action always runs the same code",
        "each version of the action runs the same code",
    ])
    def test_no_doc_says(self, claim: str) -> None:
        for name, text in DOCS.items():
            assert claim not in " ".join(text.split()), name

    def test_each_says_what_is_pinned_and_what_python_version_leaves_open(self) -> None:
        readme = _paragraph(DOCS["README.md"], "- **Pin what holds your secret.**")
        reference = _paragraph(DOCS["docs/REFERENCE.md"], "The action pins `actions/setup-python`")
        for text in (readme, reference):
            assert "setuptools" in text and "`python-version`" in text, text
        for text in (readme, reference, " ".join(_input_block("python-version").split())):
            assert "full version" in text, text


def _doc_sections() -> list[tuple[str, str, str]]:
    """(doc, heading, body) for every ``##`` section of the docs."""
    found = []
    for name, text in DOCS.items():
        parts = re.split(r"^(## .*)$", text, flags=re.MULTILINE)
        found += [(name, parts[i], parts[i + 1]) for i in range(1, len(parts) - 1, 2)]
    return found


class TestOidcRecipes:
    """An auth action that signs in with GitHub's OIDC token needs
    ``id-token: write``, which a ``permissions:`` block without it turns off."""

    OIDC = ("role-to-assume:", "workload_identity_provider:")

    def test_there_is_one(self) -> None:
        assert any(any(key in block for key in self.OIDC) for _, _, body in _doc_sections()
                   for block in _yaml_blocks(body))

    @pytest.mark.parametrize(("doc", "heading", "body"), _doc_sections(),
                             ids=[f"{d}:{h}" for d, h, _ in _doc_sections()])
    def test_its_section_grants_the_id_token(self, doc: str, heading: str, body: str) -> None:
        blocks = _yaml_blocks(body)
        if not any(key in block for block in blocks for key in self.OIDC):
            return
        assert any(re.search(r"^ *permissions:\n(?: +.*\n)*? +id-token: write\b", block, re.MULTILINE)
                   for block in blocks), (doc, heading)


def _event_condition(condition: str) -> set[str]:
    """The events an ``if:`` of ``github.event_name == '...'`` tests joined by ``||`` lets through."""
    events = set()
    for operand in condition.split("||"):
        match = re.fullmatch(r"\s*github\.event_name == '([a-z_]+)'\s*", operand)
        assert match, f"expression not supported by this test: {condition!r}"
        events.add(match.group(1))
    return events


def _workflow_events(block: str) -> dict[str, dict[str, list[str]]]:
    """The events of the workflow *block*'s ``on:`` mapping, each with its filters.

    A filter's value is a flow list (``[a, b]``) or a block list; anything else,
    or an ``on:`` written another way, fails the test.
    """
    match = re.search(r"^on:\n((?:(?: .*)?\n)*)", block, re.MULTILINE)
    assert match, "the workflow has no on: mapping"
    events: dict[str, dict[str, list[str]]] = {}
    event = flt = None
    for line in match.group(1).splitlines():
        text = line.split(" #", 1)[0].rstrip()
        if not text.strip():
            continue
        if m := re.fullmatch(r"  ([a-z_]+):", text):
            event, flt = m.group(1), None
            events[event] = {}
        elif (m := re.fullmatch(r"    ([a-z_-]+):(?: \[(.*)\])?", text)) and event:
            flt = m.group(1)
            items = m.group(2)
            events[event][flt] = [] if items is None else [i.strip() for i in items.split(",") if i.strip()]
        elif (m := re.fullmatch(r"      - (.+)", text)) and event and flt:
            events[event][flt].append(m.group(1).strip())
        else:
            raise AssertionError(f"on: line not supported by this test: {line!r}")
    return events


class TestCiRecipe:
    def _block(self) -> str:
        readme = DOCS["README.md"]
        (block,) = [b for b in _yaml_blocks(readme) if re.search(r"^    needs: test$", b, re.MULTILINE)]
        return block

    def _review_if(self) -> str:
        match = re.search(r"^  review:\n(?:    .*\n)*?    if: (.*)$", self._block(), re.MULTILINE)
        assert match, "the review job in the CI recipe has no if:"
        return match.group(1)

    def _text(self) -> str:
        paragraph = _section(DOCS["README.md"], "## Workflow recipes")
        return " ".join(paragraph[paragraph.index("**Review only once CI passes.**"):
                                  paragraph.index("**Run the gate")].split())

    def test_its_push_runs_only_on_the_default_branch(self) -> None:
        # A job its if: skips reports Success, and branch protection reads only
        # the newest run of a workflow on a commit. A push run on a pull
        # request's head commit (another branch, a tag) would stand its skipped
        # review and replies in for the pull request's failing ones.
        events = _workflow_events(self._block())
        assert set(events) <= {"push", "pull_request", "merge_group"}, events
        assert {"push", "pull_request", "merge_group"} <= set(events), events
        assert events["push"] == {"branches": ["main"]}, events["push"]

    def test_the_event_parser_reads_the_filters(self) -> None:
        block = "on:\n  push:\n    branches: [main, 'dev/*']  # x\n    tags:\n      - v*\n  pull_request:\n\njobs:\n"
        assert _workflow_events(block) == {
            "push": {"branches": ["main", "'dev/*'"], "tags": ["v*"]}, "pull_request": {},
        }

    def test_it_says_why_push_stays_on_the_default_branch(self) -> None:
        text = self._text()
        assert "a job its `if:` skips passes a required check" in text, text
        assert "only the newest run of a workflow on a commit" in text, text
        assert "a tag" in text and "`review` and `replies`" in text, text
        # And where to go when CI must run on more pushes.
        assert "the quickstart's workflow" in text, text

    def test_the_review_runs_only_where_a_pull_request_is_named(self) -> None:
        # CI also runs on push, where pr-number is empty and the step fails.
        events = _event_condition(self._review_if())
        assert {"pull_request", "merge_group"} <= events
        assert "push" not in events

    def test_it_still_waits_for_ci(self) -> None:
        # Without a status function, GitHub adds success(), so a failed
        # `needs` still skips the review.
        assert not re.search(r"\b(?:always|success|failure|cancelled)\(", self._review_if())

    def test_it_says_the_replies_job_needs_the_same_events(self) -> None:
        paragraph = _section(DOCS["README.md"], "## Workflow recipes")
        text = paragraph[paragraph.index("**Review only once CI passes.**"):paragraph.index("**Run the gate")]
        assert "`push`" in text and "replies job" in text


MAP = (ROOT / "docs" / "COMPETITOR-FEATURES.md").read_text(encoding="utf-8")


def _map_rows() -> dict[str, list[str]]:
    """The feature map's table rows, by the section they are in."""
    rows: dict[str, list[str]] = {}
    section = ""
    for line in MAP.splitlines():
        if line.startswith("## "):
            section = line[3:]
        elif line.startswith("| ") and not line.startswith("| Feature |"):
            rows.setdefault(section, []).append(line)
    return rows


def _map_row(title: str) -> tuple[str, str]:
    """The section of the feature map's row *title*, and its last cell."""
    for section, rows in _map_rows().items():
        for row in rows:
            if row.startswith(f"| {title} |"):
                return section, row.rstrip(" |").rsplit(" | ", 1)[1]
    raise AssertionError(f"no row {title!r}")


class TestUpgradeAndFeatureMapDocs:
    """What changed since 0.2.0, and what the feature map says was absorbed,
    never said more broadly than the code does."""

    def test_the_count_line_counts_the_rows(self) -> None:
        rows = _map_rows()
        absorbed, partly, deferred = (len(rows[s]) for s in ("Absorbed", "Partly absorbed", "Deferred"))
        total = absorbed + partly + deferred
        assert f"{absorbed} absorbed, {partly} partly absorbed, {deferred} deferred, of {total}." in MAP

    def test_the_readme_says_a_pull_request_too_large_to_diff_now_passes(self) -> None:
        # 0.3.0 and earlier failed such a pull request; now one whose files have no patch
        # passes unless fail-on-incomplete is on (tests/test_review_scope.py).
        readme = " ".join(DOCS["README.md"].split())
        always = readme[readme.index("Every run also does these, with no setting:"):readme.index("## Workflow recipes")]
        bullet = always[always.index("- A pull request GitHub refuses to diff as too large"):]
        bullet = bullet[:bullet.index(" - ", 2)]
        assert "which 0.3.0 and earlier failed" in bullet, bullet
        assert "no review runs and the check passes with a warning" in bullet, bullet
        assert "`fail-on-incomplete: true` to fail it, as 0.3.0 did" in bullet, bullet

    def test_mergify_draft_queues_are_deferred(self) -> None:
        # Only merge_group is handled; nothing knows Mergify's draft pull requests.
        section, cell = _map_row(
            "Merge-queue compatibility (GitHub merge_group, Mergify draft and in-place checks)",
        )
        assert section == "Partly absorbed"
        assert "Deferred: Mergify draft-PR queues" in cell, cell
        assert "`mergify/merge-queue/`" in _section(DOCS["docs/REFERENCE.md"], "## Merge queue")

    @staticmethod
    def _mergify_skip_runs_review(condition: str, event: dict[str, Any]) -> bool:
        """Whether the job-level ``if:`` *condition* of the Mergify recipe runs
        the job for the ``pull_request`` *event*.

        Only ``${{ !(A && B && ...) }}``, each term ``path == 'literal'``,
        ``path == path`` or ``startsWith(path, 'literal')``, is understood:
        anything else fails the test, so a recipe that uses more is not
        misread.
        """
        context = {"github": {
            "event": event, "repository": "acme/app", "head_ref": event["pull_request"]["head"]["ref"],
        }}

        def value(operand: str) -> Any:
            operand = operand.strip()
            if re.fullmatch(r"'[^']*'", operand):
                return operand[1:-1]
            assert re.fullmatch(r"[A-Za-z_][\w-]*(?:\.[A-Za-z_][\w-]*)*", operand), operand
            found: Any = context
            for part in operand.split("."):
                found = found.get(part) if isinstance(found, dict) else None
            return found

        def term(text: str) -> bool:
            text = text.strip()
            starts = re.fullmatch(r"startsWith\(([^,]+),\s*('[^']*')\)", text)
            if starts:
                left = value(starts.group(1))
                return isinstance(left, str) and left.startswith(value(starts.group(2)))
            left, sep, right = text.partition("==")
            assert sep, f"term not supported by this test: {text!r}"
            return bool(value(left) == value(right))

        match = re.fullmatch(r"\$\{\{\s*!\((.*)\)\s*\}\}", condition.strip())
        assert match, f"condition not supported by this test: {condition!r}"
        return not all(term(t) for t in match.group(1).split("&&"))

    def test_the_mergify_skip_is_not_keyed_on_the_branch_name_alone(self) -> None:
        # The pull request's author picks its head branch's name, and a
        # skipped job passes its required check: a skip on the name alone
        # would let any pull request opened from such a branch merge with no
        # review. Only Mergify opens a pull request as mergify[bot].
        section = _section(DOCS["docs/REFERENCE.md"], "## Merge queue")
        (block,) = [b for b in _yaml_blocks(section) if "mergify" in b]
        (condition,) = re.findall(r"^ +if: (.*)$", block, re.MULTILINE)

        def pr(login: str, repo: str, ref: str) -> dict[str, Any]:
            return {"pull_request": {"user": {"login": login}, "head": {"ref": ref, "repo": {"full_name": repo}}}}

        runs = self._mergify_skip_runs_review
        assert not runs(condition, pr("mergify[bot]", "acme/app", "mergify/merge-queue/0123abcd"))
        assert runs(condition, pr("someone", "acme/app", "mergify/merge-queue/fix-typo"))
        assert runs(condition, pr("someone", "someone/app", "mergify/merge-queue/fix-typo"))
        assert runs(condition, pr("mergify[bot]", "someone/app", "mergify/merge-queue/0123abcd"))
        assert runs(condition, pr("mergify[bot]", "acme/app", "fix-typo"))
        flat = " ".join(section.split())
        assert "Never skip the review job on the branch name alone" in flat, flat
        _, cell = _map_row("Merge-queue compatibility (GitHub merge_group, Mergify draft and in-place checks)")
        assert "only for a pull request `mergify[bot]` opened" in cell, cell
        assert "never on the branch name alone" in cell, cell
        for name, text in {**DOCS, "docs/COMPETITOR-FEATURES.md": MAP}.items():
            assert "skip that job when `github.head_ref` starts with" not in " ".join(text.split()).lower(), name

    def test_the_summary_row_says_where_the_summary_is_printed(self) -> None:
        # A review-mode run prints the summary only when posting fails; a
        # clean review posts no body, so its summary is shown nowhere.
        _, cell = _map_row("PR summary / description generation")
        assert "A posted review's body carries the review's summary." in cell, cell
        assert (
            "The log prints it only for `--dry-run`, `--local` and a review that fails to post, "
            "so a clean review's summary is not shown." in cell
        ), cell

    def test_size_skips_are_deferred(self) -> None:
        from answerable.skip import SKIP_SETTINGS

        assert not [name for name in SKIP_SETTINGS if "size" in name]
        _, cell = _map_row("Skip rules: drafts, bots, labels, branches, authors, titles, size")
        assert "size skips" in cell.split("Deferred:", 1)[1], cell

    @pytest.mark.parametrize("claim", [
        # Nothing re-reads the head before posting. GitHub refuses only a
        # commit no longer in the pull request (after a force-push), so after
        # an ordinary push the review posts on the commit it read.
        "a head that moved during the run fails the post",
        "including when the pull request's head moved after it was read",
        "(the head moved after the review was read)",
        # RunReport.summary_markdown never prints the review's summary.
        "job summary carry the review's summary",
        # A review-mode run logs it only when posting fails (cli._run_review).
        "and the job log prints it",
    ])
    def test_no_doc_says(self, claim: str) -> None:
        for name, text in {**DOCS, "docs/COMPETITOR-FEATURES.md": MAP}.items():
            assert claim not in " ".join(text.split()), name


class TestSameHeadReviews:
    """A check belongs to a commit, so any other pull request's review at the
    same head commit stands in for this one's review check, whatever its
    result. The replies check reads only unanswered findings and origins
    (tests/test_gate_policy.py), so the docs say not to keep two open pull
    requests at one head commit."""

    @staticmethod
    def _policy() -> str:
        reference = " ".join(DOCS["docs/REFERENCE.md"].split())
        return reference[reference.index("**Same head commit.**"):reference.index("## Exit codes")]

    def test_the_reference_says_any_review_at_the_head_stands_in_for_this_ones(self) -> None:
        policy = self._policy()
        assert (
            "any run of the review job for another pull request at the same head commit becomes "
            "the `review` check of every pull request at that commit, whether it passed, was "
            "skipped, carried a verdict forward or was allowed by `on-error: warn`"
        ) in policy, policy
        assert "That review read the other pull request's diff, against its own base" in policy
        assert "a hotfix branch opened into both `main` and `develop`" in policy
        assert "add a commit to one of them so the heads differ" in policy
        assert "Closing or merging the other pull request does not restore the `review` check" in policy

    def test_the_on_error_setting_says_an_allowed_error_passes_the_other_prs_at_the_head(self) -> None:
        reference = " ".join(DOCS["docs/REFERENCE.md"].split())
        bullet = reference[reference.index("- `on_error` (`on-error`):"):reference.index("- `fail_on_incomplete`")]
        assert (
            "An allowed error leaves a passing `review` check on the head commit, so it also passes "
            "the `review` check of every other pull request at that commit"
        ) in bullet, bullet

    def test_the_readme_says_so_where_the_checks_are_made_required(self) -> None:
        readme = " ".join(DOCS["README.md"].split())
        section = readme[readme.index("**Make the checks required.**"):readme.index("**Skip rules need the right events.**")]
        assert (
            "any other pull request's review at the same head commit (passed, skipped, carried "
            "forward or error-allowed) stands in for its `review` check"
        ) in section, section
        assert "a hotfix branch opened into both `main` and `develop`" in section
        assert "add a commit to one of them so the heads differ" in section


class TestForkRecipe:
    """The fork recipe skips the review job, and a skipped job passes: the
    docs say that this passes every pull request at the same head commit,
    and what the replies check does about it (tests/test_gate_policy.py)."""

    def test_the_recipe_says_a_skipped_review_passes_every_pr_at_the_head(self) -> None:
        readme = " ".join(DOCS["README.md"].split())
        recipe = readme[readme.index("**Pull requests from forks.**"):readme.index("**Sign the markers.**")]
        assert "if: github.event.pull_request.head.repo.full_name == github.repository" in recipe
        assert "passes the `review` check of any other pull request at the same head commit" in recipe
        assert "fails (result `withheld`) while a pull request from your repository is open at its head" in recipe

    def test_the_recipe_needs_the_replies_check_in_a_job_of_its_own(self) -> None:
        # The quickstart of 0.2.0 and earlier ran `mode: replies` as a step
        # of its one `review` job, and a job-level `if:` that is false skips
        # every step: with the recipe's `if:` alone nothing runs for a fork's
        # pull request, and its skipped review passes the only check of every
        # pull request at its head commit. The quickstart now has the replies
        # job of its own, and the review job's fork `if:`.
        readme = " ".join(DOCS["README.md"].split())
        recipe = readme[readme.index("**Pull requests from forks.**"):readme.index("**Sign the markers.**")]
        assert "This recipe needs the replies check in a job of its own, as the quickstart has it" in recipe
        assert "the replies job of *Run the gate even when the review fails* above, required as `replies`" in recipe
        assert (
            "a `mode: replies` step in the `review` job, as in the quickstart of 0.2.0 and earlier, "
            "is skipped with it"
        ) in recipe
        assert "The replies job above still runs" not in recipe
        quickstart = readme[readme.index("## Quickstart"):readme.index("## Workflow recipes")]
        assert "if: github.event.pull_request.head.repo.full_name == github.repository" in quickstart
        assert "replies: needs: review if: ${{ !cancelled() }}" in quickstart
        always_on = readme[readme.index("Every run also does these"):readme.index("The examples use the moving")]
        assert "That relies on the replies check running for the fork's pull request too" in always_on
        reference = " ".join(DOCS["docs/REFERENCE.md"].split())
        policy = reference[reference.index("**Same head commit.**"):]
        policy = policy[:policy.index("This is always on.")]
        assert (
            "That relies on the replies check running for the fork's pull request too: in a job of its "
            "own, as the README's fork recipe needs, not as a step of the review job that recipe skips"
        ) in policy

    def test_the_reference_says_so_where_skips_and_shared_heads_are_described(self) -> None:
        reference = DOCS["docs/REFERENCE.md"]
        skipping = " ".join(_section(reference, "## Skipping a review").split())
        assert "a skip also passes the review check of every other pull request at that commit" in skipping
        policy = " ".join(reference[reference.index("**Same head commit.**"):].split())
        policy = policy[:policy.index("This is always on.")]
        assert "When the pull request comes from a fork, any of them that comes from this repository" in policy

    def test_a_pr_from_this_repository_beside_a_fork_fails_too_and_what_restores_its_review(self) -> None:
        readme = " ".join(DOCS["README.md"].split())
        recipe = readme[readme.index("**Pull requests from forks.**"):readme.index("**Sign the markers.**")]
        assert "and so does the replies check of that pull request" in recipe
        assert "Closing the fork's pull request, or a push to it, does not restore the `review` check" in recipe
        assert "push a commit to it, or re-run its own review job" in recipe
        reference = DOCS["docs/REFERENCE.md"]
        policy = " ".join(reference[reference.index("**Same head commit.**"):].split())
        policy = policy[:policy.index("This is always on.")]
        assert "when it comes from this repository, does any of them that comes from a fork" in policy
        assert "Closing the fork's pull request, or a push to it, does not restore the `review` check" in policy
        # A replies-only run restores the commit's replies check, never its review check.
        for name, text in DOCS.items():
            flat = " ".join(text.split())
            assert "count again once its workflow runs again" not in flat, name
            assert "a commit that makes the heads differ ends it" not in flat, name

    def test_anyone_can_open_a_fork_pr_at_the_head_and_the_docs_say_what_clears_it(self) -> None:
        # The guard reads only the other pull request's origin, never whether
        # the fork's workflow ran at the commit (tests/test_gate_policy.py), so
        # a stranger's pull request from a fork fails the replies check too.
        readme = " ".join(DOCS["README.md"].split())
        recipe = readme[readme.index("**Pull requests from forks.**"):readme.index("**Sign the markers.**")]
        reference = " ".join(DOCS["docs/REFERENCE.md"].split())
        policy = reference[reference.index("**Same head commit.**"):]
        policy = policy[:policy.index("This is always on.")]
        for name, text in {"README.md": recipe, "docs/REFERENCE.md": policy}.items():
            assert "with no rights in the repository" in text, name
            assert "whether or not its workflow ran at that commit" in text, name
            assert "Close that pull request (block the user if it happens again)" in text, name
            assert "then get a fresh replies run" in text, name
        assert "re-run your pull request's replies job, or push a commit to it" in recipe
        assert "re-run the replies job of the pull request from this repository, or push a commit to it" in policy

    def test_the_reference_says_every_open_pr_is_read_as_the_commits_list_leaves_forks_out(self) -> None:
        # On the base repository commits/{sha}/pulls never lists a pull
        # request from a fork (tests/test_gate_policy.py).
        reference = " ".join(DOCS["docs/REFERENCE.md"].split())
        policy = reference[reference.index("**Same head commit.**"):]
        policy = policy[:policy.index("This is always on.")]
        assert "It reads the repository's whole list of open pull requests, up to 5,000, on every run" in policy
        assert "`commits/{sha}/pulls` too, which is never complete" in policy
        assert "never one from a fork" in policy
        assert "except one into another repository that `commits/{sha}/pulls` names" in policy
        assert "a repository with more than 5,000 open pull requests fails every replies check" in policy
        for name, text in DOCS.items():
            flat = " ".join(text.split())
            assert "complete only when it names the pull request itself" not in flat, name

    def test_observe_does_not_relax_a_fork_beside_a_pr_from_this_repository(self) -> None:
        reference = " ".join(DOCS["docs/REFERENCE.md"].split())
        bullet = reference[reference.index("- `observe` (`observe`):"):reference.index("- `on_error` (`on-error`):")]
        assert "So, in replies mode, does a pull request from a fork at the same head commit" in bullet
        policy = reference[reference.index("**Same head commit.**"):]
        policy = policy[:policy.index("This is always on.")]
        assert "whichever event runs it, `observe` or not" in policy
        replies = reference[reference.index("| `--mode replies` |"):]
        replies = replies[:replies.index("| `merge_group` event")]
        assert "a pull request from a fork beside one from this repository still does" in replies


class TestDisputeCheckDocs:
    """When a dispute left unchecked past the 50-person permission budget
    fails the review (``dispute check``, review.py's
    ``_check_fixed_candidates``): a context budget that left it out, or a
    session cap with a dispute shown (B5)."""

    def test_who_can_answer_names_both_triggers(self) -> None:
        text = " ".join(_section(DOCS["docs/REFERENCE.md"], "### Who can answer").split())
        assert (
            "(if the check's context budget leaves a dispute out then, or the check stops at a "
            "[session cap](#models-effort-and-caps) with a dispute shown, and the budget may be why, "
            "the review fails)"
        ) in text

    def test_the_quickstarts_review_job_says_it_fails_on_a_dispute_check(self) -> None:
        # Its jq step fails on failure_reason "incomplete", which is no
        # breakage (cli._exit_inputs).
        lines = DOCS["README.md"].splitlines()
        at = next(n for n, line in enumerate(lines) if "jq -e '(.outcome == \"passed\"" in line)
        while not lines[at].strip().startswith("#"):
            at -= 1
        indent = lines[at].index("#")
        comment: list[str] = []
        while lines[at].startswith(" " * indent + "#"):
            comment.insert(0, lines[at].strip().removeprefix("#").strip())
            at -= 1
        text = " ".join(comment)
        assert text.startswith("Findings are held by the replies job."), text
        assert "or the fix check left a dispute unchecked past the permission budget" in text, text
