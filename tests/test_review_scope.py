"""PRReviewer's diff scope and coverage: what is sent, what is said (host and SDK mocked)."""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from hosts import trusted

from answerable import cli
from answerable.gitattributes import GitAttributes
from answerable.github import DiffTooLargeError, PRFile, PRFileList
from answerable.markers import REVIEW_MARKER, parse_marker
from answerable.report import RunReport
from answerable.review import PRReviewer, ReviewFinding, ReviewResult
from answerable.scope import Coverage
from answerable.sdk import QueryResult, QueryUsage
from answerable.settings import Settings

SHA = "e" * 40
PATCH = "@@ -1,2 +1,3 @@\n one\n+two\n three"


def _file(path: str, *lines: str) -> str:
    body = "".join(f"+{line}\n" for line in lines) or "+x\n"
    return (
        f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
        f"@@ -0,0 +1,{max(len(lines), 1)} @@\n{body}"
    )


APP, LOCK, DOC = _file("src/app.py", "code"), _file("yarn.lock", "dep"), _file("docs/a.md", "doc")


def _host(diff: object = APP + LOCK) -> MagicMock:
    host = MagicMock()
    if isinstance(diff, BaseException):
        host.get_pr_diff.side_effect = diff
    else:
        host.get_pr_diff.return_value = diff
    host.get_pr_info.return_value = {"title": "T", "body": ""}
    host.list_issues.return_value = []
    host.get_pr_review_threads.return_value = []
    host.get_pr_head_sha.return_value = SHA
    return trusted(host)


def _reviewer(host: MagicMock, settings: Settings | None = None, **kwargs: Any) -> PRReviewer:
    base = {"verify_findings": False, "dedupe_findings": False, "resolve_fixed_threads": False}
    values = {**base, **(settings.as_dict() if settings else {})}
    return PRReviewer("o/r", code_host=host, settings=Settings(values), **kwargs)


def _answer() -> QueryResult:
    return QueryResult(
        response=json.dumps({"summary": "ok", "findings": []}),
        usage=QueryUsage(total_tokens=10, total_cost_usd=0.01),
    )


async def _review(reviewer: PRReviewer) -> tuple[ReviewResult, AsyncMock]:
    with patch("answerable.review.query", new_callable=AsyncMock) as query:
        query.return_value = _answer()
        result = await reviewer.review(7)
    return result, query


def _prompt(query: AsyncMock) -> str:
    prompt: str = query.call_args.kwargs["prompt"]
    return prompt


class TestScope:
    @pytest.mark.asyncio
    async def test_noise_is_left_out_and_recorded(self) -> None:
        result, query = await _review(_reviewer(_host()))
        assert "+code" in _prompt(query) and "yarn.lock" not in _prompt(query)
        assert result.coverage.excluded == [("yarn.lock", "lockfile")]
        assert result.coverage.files == 2
        assert result.complete and result.whole_diff
        assert result.diff == APP + LOCK

    @pytest.mark.asyncio
    async def test_exclude_paths(self) -> None:
        reviewer = _reviewer(_host(APP + DOC), Settings({"exclude_paths": ["docs/**"]}))
        result, query = await _review(reviewer)
        assert "docs/a.md" not in _prompt(query)
        assert result.coverage.excluded == [("docs/a.md", "exclude-paths")]

    @pytest.mark.asyncio
    async def test_include_paths(self) -> None:
        reviewer = _reviewer(_host(APP + DOC), Settings({"include_paths": ["docs/"]}))
        _, query = await _review(reviewer)
        assert "+doc" in _prompt(query) and "src/app.py" not in _prompt(query)

    @pytest.mark.asyncio
    async def test_gitattributes(self) -> None:
        attributes = GitAttributes.parse("docs/** linguist-generated\n")
        settings = Settings({"gitattributes_filter": "generated"})
        result, query = await _review(_reviewer(_host(APP + DOC), settings, gitattributes=attributes))
        assert "docs/a.md" not in _prompt(query)
        assert result.coverage.excluded == [("docs/a.md", "gitattributes")]

    @pytest.mark.asyncio
    async def test_nothing_left_starts_no_session(self) -> None:
        result, query = await _review(_reviewer(_host(LOCK)))
        query.assert_not_awaited()
        assert result.summary == "Nothing to review: every changed file was left out of the review."
        assert result.complete and result.findings == []

    @pytest.mark.asyncio
    async def test_files_cut_for_size_make_it_incomplete(self) -> None:
        big = _file("src/big.py", *["x" * 60] * 40)
        reviewer = _reviewer(_host(APP + big), Settings({"max_diff_chars": len(APP) + 10}))
        result, query = await _review(reviewer)
        assert result.coverage.omitted == [("src/big.py", "size")]
        assert not result.complete
        assert "[1 file(s) omitted due to size limits]" in _prompt(query)

    @pytest.mark.asyncio
    async def test_sharded_coverage(self) -> None:
        files = [_file(f"src/f{i}.py", *["x" * 20] * 5) for i in range(3)]
        settings = Settings({"max_diff_chars": len(files[0]) + 5, "max_shards": 2})
        result, query = await _review(_reviewer(_host("".join(files) + LOCK), settings))
        assert query.await_count == 2
        assert result.coverage.omitted == [("src/f2.py", "size")]
        assert result.coverage.excluded == [("yarn.lock", "lockfile")]
        assert not result.whole_diff


class TestTooLarge:
    @pytest.mark.asyncio
    async def test_a_refused_diff_is_built_from_the_file_list(self) -> None:
        host = _host(DiffTooLargeError("HTTP 406: Sorry, the diff exceeded", status=406))
        host.get_pr_files.return_value = PRFileList(files=(
            PRFile("src/a.py", patch=PATCH, changes=1),
            PRFile("src/huge.py", patch=None, changes=9000),
        ), total=3005)
        result, query = await _review(_reviewer(host))
        assert "+two" in _prompt(query)
        assert result.coverage.omitted == [("src/huge.py", "no-patch")]
        assert result.coverage.unlisted == 3003
        assert result.coverage.files == 3005
        assert not result.complete
        assert result.head_sha == SHA

    @pytest.mark.asyncio
    async def test_nothing_with_a_patch(self) -> None:
        host = _host(DiffTooLargeError("HTTP 406", status=406))
        host.get_pr_files.return_value = PRFileList(files=(PRFile("big.bin", patch=None, changes=5),), total=1)
        result, query = await _review(_reviewer(host))
        query.assert_not_awaited()
        assert result.summary == "Nothing to review: GitHub gave no diff text for any changed file."
        assert not result.complete

    @pytest.mark.asyncio
    async def test_files_left_out_of_the_built_diff_still_count_as_changed(self) -> None:
        host = _host(DiffTooLargeError("HTTP 406: Sorry, the diff exceeded", status=406))
        host.get_pr_files.return_value = PRFileList(files=(
            PRFile("src/a.py", patch=PATCH, changes=1),
            PRFile("package-lock.json", patch=None, changes=40000),
            PRFile(".github/workflows/deploy.yml", patch=None, changes=5000),
            PRFile("answerable.toml", patch="not a hunk", changes=3),
        ), total=4)
        result, _ = await _review(_reviewer(host))
        assert result.listed_paths == {
            "src/a.py", "package-lock.json", ".github/workflows/deploy.yml", "answerable.toml",
        }
        report = RunReport()
        report.trusted_paths = ["answerable.toml"]
        log = logging.getLogger("test")
        cli._note_trusted_file_edits(result, log, report)
        cli._note_sensitive_paths(result, Settings(), log, report)
        assert report.counts["Sensitive paths changed"] == 3
        trusted_note, sensitive_note = report.notes
        assert trusted_note.startswith("Changes to `answerable.toml` apply after merge")
        for path in ("package-lock.json", ".github/workflows/deploy.yml", "answerable.toml"):
            assert f"`{path}`" in sensitive_note

    @pytest.mark.asyncio
    async def test_files_with_no_patch_at_all_still_count_as_changed(self) -> None:
        host = _host(DiffTooLargeError("HTTP 406", status=406))
        host.get_pr_files.return_value = PRFileList(files=(
            PRFile(".github/workflows/deploy.yml", patch=None, changes=5000),
        ), total=1)
        result, query = await _review(_reviewer(host))
        query.assert_not_awaited()
        assert result.diff == ""
        assert result.listed_paths == {".github/workflows/deploy.yml"}
        report = RunReport()
        cli._note_sensitive_paths(result, Settings(), logging.getLogger("test"), report)
        assert report.counts["Sensitive paths changed"] == 1

    @pytest.mark.asyncio
    async def test_a_diff_from_github_lists_no_paths(self) -> None:
        result, _ = await _review(_reviewer(_host()))
        assert result.listed_paths == frozenset()

    # 0.2.0 failed every pull request GitHub refused to diff. Now one whose
    # files GitHub gives no patch for passes with a warning, unless
    # fail-on-incomplete is on (the README's always-on list says so).
    @pytest.mark.parametrize(("argv", "code", "result"), [
        ((), 0, "passed"),
        (("--fail-on-incomplete",), 1, "failed-incomplete"),
    ])
    def test_a_refused_diff_with_no_patch_passes_unless_fail_on_incomplete(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], argv: tuple[str, ...], code: int, result: str,
    ) -> None:
        from test_cli_scope import FakeBranchHost, _pr_host

        host = _host(DiffTooLargeError("HTTP 406: Sorry, the diff exceeded", status=406))
        host.get_pr_files.return_value = PRFileList(
            files=(PRFile("src/huge.py", patch=None, changes=25000),), total=1,
        )
        record, outputs = tmp_path / "run.json", tmp_path / "outputs"
        outputs.write_text("")
        with (
            patch.object(sys, "argv", ["answerable", "--repo", "o/r", "--pr", "7", "--run-record", str(record), *argv]),
            patch.dict("os.environ", {"GITHUB_ACTIONS": "true", "GITHUB_OUTPUT": str(outputs), "ANTHROPIC_API_KEY": "k"}),
            patch("answerable.cli._load_review_defaults", return_value={}),
            patch("answerable.cli._config_host", return_value=FakeBranchHost()),
            patch("answerable.cli._pr_host", return_value=_pr_host()),
            patch("answerable.cli.find_exposed_credentials", return_value=[]),
            patch("answerable.cli.PRReviewer", side_effect=lambda *a, **kw: PRReviewer(*a, **{**kw, "code_host": host})),
            patch("answerable.review.query", new_callable=AsyncMock) as query,
        ):
            try:
                cli.main()
                exit_code = 0
            except SystemExit as exc:
                exit_code = int(exc.code or 0)
        out = capsys.readouterr().out
        query.assert_not_awaited()
        host.post_pr_review.assert_not_called()
        assert (exit_code, json.loads(record.read_text())["result"]) == (code, result)
        assert f"result={result}\n" in outputs.read_text()
        assert "::warning title=Answerable::The review did not read every changed file in full" in out


class TestReviewBody:
    def _posted(self, coverage: Coverage | None) -> str:
        host = _host()
        reviewer = _reviewer(host)
        diff = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1,2 +1,3 @@\n one\n+two\n three\n"
        finding = ReviewFinding(file="a.py", line=2, severity="bug", title="Bug", description="d", fix_plan="f")
        reviewer.post_review(42, [finding], "s", diff=diff, head_sha=SHA, coverage=coverage)
        body: str = host.post_pr_review.call_args.args[1]["body"]
        return body

    def test_not_reviewed_line(self) -> None:
        coverage = Coverage(files=4, excluded=[("yarn.lock", "lockfile")],
                            omitted=[("src/@team/x.py", "size")], unlisted=1)
        body = self._posted(coverage)
        assert (
            "**Not reviewed:** 3 files (lockfiles: 1, over the size limits: 1, past the files "
            "GitHub lists: 1): yarn.lock, `src/@team/x.py`." in body
        )
        assert parse_marker(body, REVIEW_MARKER) is not None

    def test_hostile_paths_are_shown_inert(self) -> None:
        coverage = Coverage(files=2, excluded=[("<!--x/yarn.lock", "lockfile")],
                            omitted=[("a\u202eb.py", "size")])
        body = self._posted(coverage)
        assert "`<! --x/yarn.lock`" in body and "\u202e" not in body

    def test_no_line_when_everything_was_read(self) -> None:
        assert "Not reviewed" not in self._posted(Coverage(files=1))
        assert "Not reviewed" not in self._posted(None)

    def test_gitattributes_change_the_config_digest(self) -> None:
        settings = Settings({"gitattributes_filter": "generated"})
        one = _reviewer(_host(), settings, gitattributes=GitAttributes.parse("a linguist-generated\n"))
        two = _reviewer(_host(), settings, gitattributes=GitAttributes.parse("b linguist-generated\n"))
        none = _reviewer(_host(), settings)
        cfg = {r._review_stamp(1, "d", SHA, complete=True).cfg for r in (one, two, none)}
        assert len(cfg) == 3
        off = _reviewer(_host(), gitattributes=GitAttributes.parse("a linguist-generated\n"))
        assert off._review_stamp(1, "d", SHA, complete=True).cfg == _reviewer(_host())._review_stamp(
            1, "d", SHA, complete=True,
        ).cfg
