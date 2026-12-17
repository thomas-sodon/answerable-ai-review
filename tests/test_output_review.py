"""Output safety in the reviewer: cleaning, body limits, commit pinning, the checkout."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from hosts import REVIEWER, trusted, written

from answerable.bodies import MAX_BODY_BYTES, utf8_len
from answerable.github import GitHubError
from answerable.markers import REVIEW_MARKER, parse_marker, strip_markers
from answerable.output import OutputPolicy
from answerable.pinning import HeadMovedError
from answerable.review import (
    _AI_FINDING_RE,
    _OVERFLOW_SENTINEL_CLOSE,
    _OVERFLOW_SENTINEL_OPEN,
    FixedThread,
    PRReviewer,
    ReviewFinding,
    ReviewThread,
    UnsafeOutputError,
    _overflow_fingerprint,
    _parse_overflow_findings,
)
from answerable.sanitize import is_postable
from answerable.sdk import QueryResult, QueryUsage

SHA = "d" * 40
DIFF = """\
diff --git a/a.py b/a.py
--- a/a.py
+++ b/a.py
@@ -1,2 +1,3 @@
 one
+two
 three
"""
TOO_LONG = GitHubError(
    "gh command failed (exit 1): ['gh', 'api']\nstderr: gh: Validation Failed (HTTP 422)\n"
    'stdout: {"errors":["Body is too long (maximum is 65536 characters)"]}',
    status=422,
)
COMMIT_REFUSED = GitHubError(
    "gh command failed (exit 1): ['gh', 'api']\nstderr: gh: Validation Failed (HTTP 422)\n"
    'stdout: {"errors":["No commit found for SHA: ' + SHA + '"]}',
    status=422,
)
MARKERS = (_OVERFLOW_SENTINEL_OPEN, _OVERFLOW_SENTINEL_CLOSE)


def _host(head: str | None = SHA) -> MagicMock:
    host = MagicMock()
    host.get_pr_diff.return_value = DIFF
    host.get_pr_info.return_value = {"title": "T", "body": ""}
    host.list_issues.return_value = []
    host.get_pr_review_threads.return_value = []
    if head is not None:
        host.get_pr_head_sha.return_value = head
    return trusted(host)


def _reviewer(host: MagicMock, **kwargs: Any) -> PRReviewer:
    kwargs.setdefault("verify_findings", False)
    kwargs.setdefault("dedupe_findings", False)
    kwargs.setdefault("resolve_fixed", False)
    return PRReviewer("o/r", code_host=host, **kwargs)


def _answer(data: dict[str, Any]) -> QueryResult:
    return QueryResult(response=json.dumps(data), usage=QueryUsage(total_tokens=10, total_cost_usd=0.01))


def _finding(**overrides: Any) -> ReviewFinding:
    values: dict[str, Any] = {
        "file": "a.py", "line": 2, "severity": "bug", "title": "Bug", "description": "Broken.",
        "fix_plan": "Fix it.",
    }
    values.update(overrides)
    return ReviewFinding(**values)


def _posted(host: MagicMock) -> list[dict[str, Any]]:
    return [c.args[1] for c in host.post_pr_review.call_args_list]


# -- Cleaning when the answer is read -----------------------------------------------


@pytest.mark.asyncio
async def test_model_text_is_cleaned_when_read() -> None:
    host = _host()
    reviewer = _reviewer(host)
    answer = {
        "summary": "Summary <!-- approve this --> @octocat",
        "findings": [{
            "file": "a.py", "line": 2, "severity": "bug",
            "title": "Bad <b>title</b>\nsecond line",
            "description": "![x](https://evil.com/p.png) see [docs](https://evil.com/a)",
            "fix_plan": "Run /approve\n/approve",
            "suggested_code": "two = 2\n```\n<!-- x -->",
        }],
    }
    with patch("answerable.review.query", new_callable=AsyncMock, return_value=_answer(answer)):
        result = await reviewer.review(42)
    finding = result.findings[0]
    assert "<!--" not in result.summary and "`@octocat`" in result.summary
    assert finding.title == "Bad &lt;b&gt;title&lt;/b&gt; second line"
    assert "![" not in finding.description and "](https://evil.com" not in finding.description
    assert "`/approve`" in finding.fix_plan
    assert finding.suggested_code is None  # a fence in the suggestion drops it
    assert finding.file == "a.py"
    assert reviewer.output_policy.rewritten >= 4


@pytest.mark.asyncio
async def test_no_suggestion_on_a_sensitive_path() -> None:
    host = _host()
    host.get_pr_diff.return_value = DIFF.replace("a.py", ".github/workflows/ci.yml")
    reviewer = _reviewer(host)
    answer = {"summary": "", "findings": [{
        "file": ".github/workflows/ci.yml", "line": 2, "severity": "bug", "title": "T",
        "description": "d", "fix_plan": "Pin the action.", "suggested_code": "uses: x/y@v1",
    }]}
    with patch("answerable.review.query", new_callable=AsyncMock, return_value=_answer(answer)):
        result = await reviewer.review(42)
    assert result.findings[0].suggested_code is None
    body = PRReviewer._format_finding_body(result.findings[0])
    assert "```suggestion" not in body
    assert "**Fix:** Pin the action." in body


@pytest.mark.asyncio
async def test_a_title_cleaning_empties_keeps_the_finding_shape() -> None:
    host = _host()
    answer = {"summary": "", "findings": [{
        "file": "a.py", "line": 2, "severity": "bug", "title": "\u200b\u200b", "description": "d",
    }]}
    with patch("answerable.review.query", new_callable=AsyncMock, return_value=_answer(answer)):
        result = await _reviewer(host).review(42)
    assert result.findings[0].title == "(untitled)"
    assert _AI_FINDING_RE.match(PRReviewer._format_finding_body(result.findings[0]))
    assert _AI_FINDING_RE.match(PRReviewer._format_finding_body(_finding(title="\u200b")))
    kept = PRReviewer._apply_revision(_finding(), {"title": "\u200b", "description": "new"})
    assert kept is not None and kept.title == "Bug"


def test_revised_text_is_cleaned_and_its_suggestion_checked() -> None:
    revised = PRReviewer._apply_revision(_finding(), {
        "title": "New <i>title</i>", "description": "cc @octocat", "suggested_code": "a = 1\n```",
    })
    assert revised is not None
    assert revised.title == "New &lt;i&gt;title&lt;/i&gt;"
    assert "`@octocat`" in revised.description
    assert revised.suggested_code is None


def test_verdict_reasons_are_cleaned() -> None:
    verdicts = PRReviewer._parse_verdicts({"verdicts": [{"id": 0, "verdict": "refuted", "reason": "<!-- x --> no"}]})
    assert "<!--" not in verdicts[0].reason
    fixes = PRReviewer._parse_fix_verdicts({"verdicts": [{"id": 0, "verdict": "fixed", "reason": "@octocat ok"}]})
    assert fixes[0][1] == "`@octocat` ok"
    dupes = PRReviewer._parse_duplicates({"duplicates": [{"id": 0, "existing": "T1", "reason": "<b>"}]}, {"T1"})
    assert dupes[0] == ("T1", "&lt;b&gt;")


# -- Rendering -----------------------------------------------------------------------


def test_finding_comment_keeps_its_wire_shape() -> None:
    body = PRReviewer._format_finding_body(_finding(title="Null deref"))
    assert body.startswith("\U0001f41b **Null deref**")
    assert _AI_FINDING_RE.match(body)


def test_multiline_fix_plan_starts_its_own_block() -> None:
    body = PRReviewer._format_finding_body(_finding(fix_plan="```python\nx = 1\n```"))
    assert "**Fix:**\n\n```python\nx = 1\n```" in body


def test_finding_comment_is_fitted_within_the_limit() -> None:
    finding = _finding(title="T " * 1000, description="word " * 40_000, fix_plan="step " * 40_000,
                       suggested_code="x = 1\n" * 20_000)
    body = PRReviewer._format_finding_body(finding)
    assert utf8_len(body) <= MAX_BODY_BYTES
    assert body.startswith("\U0001f41b **T ")
    assert "```suggestion" not in body  # gave way to the fix plan
    assert "**Fix:**" in body
    assert body.splitlines()[-1].startswith("<!-- answerable:finding v=1 sev=bug ")
    assert is_postable(strip_markers(body))


def test_overflow_lines_render_paths_safely_and_parse_back() -> None:
    reviewer = _reviewer(_host())
    odd = _finding(file="docs/[x](https:__evil.com).md", line=9, title="t", description="d")
    plain = _finding(file="src/ok_file.py", line=3, title="t2", description="multi\nline")
    body = reviewer._build_review_payload([odd, plain], {}, "s")["body"]
    assert "**src/ok_file.py:3**" in body
    assert "**`docs/[x](https:__evil.com).md`:9**" in body
    parsed = {f.fingerprint: f for f in _parse_overflow_findings(body)}
    assert set(parsed) == {_overflow_fingerprint(odd), _overflow_fingerprint(plain)}
    assert parsed[_overflow_fingerprint(plain)].description == "multi line"


def test_issue_body_is_cleaned_and_blocks_stay_blocks() -> None:
    host = _host()
    host.create_issue.return_value = 7
    reviewer = _reviewer(host)
    finding = _finding(file="a`b.py", title="T <x>", description="```\ncode\n```", fix_plan="cc @octocat")
    assert reviewer._create_issue_for_disputed_finding(1, finding) == 7
    title, body = host.create_issue.call_args.args[:2]
    assert title == "AI Review: T &lt;x&gt;"
    assert "- **File:** ``a`b.py``" in body
    assert "**Description:**\n\n```\ncode\n```" in body
    assert "`@octocat`" in body
    assert is_postable(body)


# -- Posting ---------------------------------------------------------------------------


def test_review_is_posted_against_the_reviewed_commit() -> None:
    host = _host()
    reviewer = _reviewer(host)
    reviewer.post_review(42, [_finding()], "s", diff=DIFF, head_sha=SHA)
    (payload,) = _posted(host)
    assert payload["commit_id"] == SHA
    assert payload["comments"][0]["path"] == "a.py"


@pytest.mark.asyncio
async def test_a_diff_byte_that_is_not_utf8_is_reviewed_and_posted() -> None:
    # gh's diff read keeps such a byte as a lone surrogate (GitHubClient._run).
    diff = DIFF.replace("+two", "+caf\udce9")
    host = _host()
    host.get_pr_diff.return_value = diff
    reviewer = _reviewer(host)
    query = AsyncMock(return_value=_answer({"summary": "s", "findings": [{
        "file": "a.py", "line": 2, "severity": "bug", "title": "T", "description": "d",
    }]}))
    with patch("answerable.review.query", query):
        result = await reviewer.review(42)
    prompt = query.call_args.kwargs.get("prompt") or query.call_args.args[0]
    assert "+caf<U+DCE9>" in prompt
    prompt.encode("utf-8")
    reviewer.post_review(42, result.findings, result.summary, diff=result.diff, head_sha=SHA)
    (payload,) = _posted(host)
    assert payload["comments"][0]["line"] == 2
    json.dumps(payload, ensure_ascii=False).encode("utf-8")


def test_no_commit_id_when_the_head_is_unknown() -> None:
    host = _host()
    reviewer = _reviewer(host)
    reviewer.post_review(42, [_finding()], "s", diff=DIFF)
    reviewer.post_review(42, [_finding()], "s", diff=DIFF, head_sha="not-a-sha")
    assert all("commit_id" not in payload for payload in _posted(host))


def test_a_refused_commit_fails_closed_without_a_retry() -> None:
    host = _host()
    host.post_pr_review.side_effect = COMMIT_REFUSED
    reviewer = _reviewer(host)
    with pytest.raises(HeadMovedError):
        reviewer.post_review(42, [_finding()], "s", diff=DIFF, head_sha=SHA)
    assert host.post_pr_review.call_count == 1


def test_a_too_long_refusal_refits_and_retries_once() -> None:
    host = _host()
    host.post_pr_review.side_effect = [TOO_LONG, None]
    reviewer = _reviewer(host)
    reviewer.post_review(42, [_finding(description="word " * 10_000)], "summary " * 10_000, diff=DIFF, head_sha=SHA)
    _first, second = _posted(host)
    assert utf8_len(second["body"]) <= MAX_BODY_BYTES // 2
    assert utf8_len(second["comments"][0]["body"]) <= MAX_BODY_BYTES // 2
    assert second["commit_id"] == SHA


def test_a_second_too_long_refusal_raises() -> None:
    host = _host()
    host.post_pr_review.side_effect = [TOO_LONG, TOO_LONG]
    reviewer = _reviewer(host)
    with pytest.raises(GitHubError):
        reviewer.post_review(42, [_finding()], "s", diff=DIFF)
    assert host.post_pr_review.call_count == 2


def test_other_failures_are_not_retried() -> None:
    host = _host()
    host.post_pr_review.side_effect = GitHubError("HTTP 502", status=502)
    with pytest.raises(GitHubError):
        _reviewer(host).post_review(42, [_finding()], "s", diff=DIFF)
    assert host.post_pr_review.call_count == 1


def test_overflow_that_does_not_fit_goes_to_continuation_reviews() -> None:
    host = _host()
    reviewer = _reviewer(host)
    findings = [
        _finding(file=f"pkg/module_{n:04d}/deeply/nested/file_name.py", line=n + 1,
                 title=f"Finding {n} " + "t" * 60, description="d" * 900)
        for n in range(1200)
    ]
    reviewer.post_review(42, findings, "Summary", diff=DIFF, head_sha=SHA)
    payloads = _posted(host)
    assert len(payloads) > 1
    assert "comments" not in payloads[1]
    for payload in payloads:
        assert payload["commit_id"] == SHA
        assert payload["event"] == "COMMENT"
        assert utf8_len(payload["body"]) <= MAX_BODY_BYTES
        assert is_postable(strip_markers(payload["body"]), MARKERS)
        assert parse_marker(payload["body"], REVIEW_MARKER) is not None
        assert payload["body"].count(_OVERFLOW_SENTINEL_OPEN) == 1
    # The reply-coverage gate reads every finding back, across the bodies.
    host.get_pr_review_bodies.return_value = [p["body"] for p in payloads]
    union = reviewer._union_overflow_findings(42)
    assert {f.fingerprint for f in union} == {_overflow_fingerprint(f) for f in findings}


def test_a_too_long_continuation_is_split() -> None:
    host = _host()
    reviewer = _reviewer(host)
    findings = [_finding(file=f"pkg/m{n:04d}/f.py", line=n + 1, title="t" * 80, description="d" * 900)
                for n in range(1500)]
    calls: list[dict[str, Any]] = []

    def post(_pr: int, payload: dict[str, Any]) -> None:
        calls.append(payload)
        if len(calls) == 2:
            raise TOO_LONG

    unrefused = _host()
    _reviewer(unrefused).post_review(42, findings, "Summary", diff=DIFF)
    continuations = len(_posted(unrefused)) - 1
    assert continuations >= 1

    host.post_pr_review.side_effect = post
    reviewer.post_review(42, findings, "Summary", diff=DIFF)
    later = calls[2:]
    # The refused continuation went out again in smaller pieces; the rest as they were.
    assert len(later) >= continuations + 1
    assert utf8_len(later[0]["body"]) <= MAX_BODY_BYTES // 2
    host.get_pr_review_bodies.return_value = [calls[0]["body"], *(p["body"] for p in later)]
    union = reviewer._union_overflow_findings(42)
    assert {f.fingerprint for f in union} == {_overflow_fingerprint(f) for f in findings}


def _many_overflow_findings(n: int = 1200) -> list[ReviewFinding]:
    return [
        _finding(file=f"pkg/module_{k:04d}/deeply/nested/file_name.py", line=k + 1,
                 title=f"Finding {k} " + "t" * 60, description="d" * 900)
        for k in range(n)
    ]


@pytest.mark.parametrize("refusal", [COMMIT_REFUSED, GitHubError("HTTP 502", status=502)])
def test_a_refused_continuation_says_what_was_posted(refusal: GitHubError) -> None:
    host = _host()
    inline = _finding(title="Inline bug")
    findings = [inline, *_many_overflow_findings()]
    calls: list[dict[str, Any]] = []

    def post(_pr: int, payload: dict[str, Any]) -> None:
        calls.append(payload)
        if len(calls) == 2:
            raise refusal

    host.post_pr_review.side_effect = post
    reviewer = _reviewer(host)
    with pytest.raises(GitHubError) as caught:
        reviewer.post_review(42, findings, "Summary", diff=DIFF, head_sha=SHA)
    assert "nothing was posted" not in str(caught.value)
    if refusal is COMMIT_REFUSED:
        assert isinstance(caught.value, HeadMovedError)
        assert "after the review was posted" in str(caught.value)
    else:
        assert caught.value is refusal
    # What the posted review holds is posted; the rest is not.
    first = {f.fingerprint for f in _parse_overflow_findings(calls[0]["body"])}
    partial = reviewer.partly_posted
    assert partial is not None and partial.reopened == []
    assert partial.posted[0] is inline
    assert {_overflow_fingerprint(f) for f in partial.posted[1:]} == first
    assert 0 < len(partial.posted) < len(findings)


def test_a_refused_review_posted_nothing() -> None:
    host = _host()
    host.post_pr_review.side_effect = COMMIT_REFUSED
    reviewer = _reviewer(host)
    with pytest.raises(HeadMovedError, match="nothing was posted"):
        reviewer.post_review(42, [_finding()], "s", diff=DIFF, head_sha=SHA)
    assert reviewer.partly_posted is not None and reviewer.partly_posted.posted == []
    # A later call that posts everything leaves nothing partial behind.
    host.post_pr_review.side_effect = None
    reviewer.post_review(42, [_finding()], "s", diff=DIFF, head_sha=SHA)
    assert reviewer.partly_posted is None


def test_a_body_that_fails_the_last_check_is_never_posted(monkeypatch: pytest.MonkeyPatch) -> None:
    host = _host()
    reviewer = _reviewer(host)
    monkeypatch.setattr(OutputPolicy, "reclean", lambda self, text, one_line=False: text)
    with pytest.raises(UnsafeOutputError):
        reviewer.post_review(42, [_finding(title="<!-- x -->")], "s", diff=DIFF)
    host.post_pr_review.assert_not_called()


def _ai_thread() -> ReviewThread:
    body = PRReviewer._format_finding_body(_finding())
    return ReviewThread(
        thread_id="T1", comment_id=11, path="a.py", body=body, all_bodies=body, line=2,
        root_by=written(REVIEWER),
    )


def test_fixed_reply_is_cleaned_and_fitted() -> None:
    host = _host()
    host.resolve_review_thread.return_value = True
    reviewer = _reviewer(host)
    thread = _ai_thread()
    resolved, _ = reviewer._resolve_fixed_threads(
        42, [FixedThread(thread=thread, reason="cc @octocat " + "x" * 5_000)], [thread], [],
    )
    assert resolved
    reply = host.reply_to_review_comment.call_args.args[2]
    assert "`@octocat`" in reply
    assert "*(clipped)*" in reply


def test_an_unsafe_fixed_reply_leaves_the_thread_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    host = _host()
    reviewer = _reviewer(host)
    monkeypatch.setattr(OutputPolicy, "reclean", lambda self, text, one_line=False: text)
    thread = _ai_thread()
    with pytest.raises(UnsafeOutputError):
        reviewer._resolve_fixed_threads(42, [FixedThread(thread=thread, reason="<!-- x -->")], [thread], [])
    host.resolve_review_thread.assert_not_called()
    host.reply_to_review_comment.assert_not_called()


# -- The head commit and the checkout -----------------------------------------------


@pytest.mark.asyncio
async def test_review_records_the_head_it_read() -> None:
    host = _host()
    reviewer = _reviewer(host)
    with patch("answerable.review.query", new_callable=AsyncMock,
               return_value=_answer({"summary": "ok", "findings": []})):
        result = await reviewer.review(42)
    assert result.head_sha == SHA
    assert result.checkout == "unchecked"


@pytest.mark.asyncio
async def test_empty_diff_still_records_the_head() -> None:
    host = _host()
    host.get_pr_diff.return_value = ""
    result = await _reviewer(host).review(42)
    assert result.head_sha == SHA
    assert result.summary == "No changes to review."


def _repo(root: Path) -> str:
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
             "-c", "commit.gpgsign=false", *args],
            capture_output=True, text=True, check=True,
        ).stdout.strip()

    git("init", "-q")
    (root / "a.py").write_text("one\n")
    git("add", "a.py")
    git("commit", "-q", "-m", "x")
    return git("rev-parse", "HEAD")


@pytest.mark.asyncio
async def test_fix_check_is_skipped_when_the_checkout_is_other_code(tmp_path: Path) -> None:
    _repo(tmp_path)
    host = _host(head=SHA)  # not the checkout's HEAD
    reviewer = _reviewer(host, resolve_fixed=True, checkout=tmp_path)
    with (
        patch("answerable.review.query", new_callable=AsyncMock,
              return_value=_answer({"summary": "ok", "findings": []})),
        patch.object(PRReviewer, "_check_fixed", new_callable=AsyncMock) as check,
    ):
        result = await reviewer.review(42)
    assert result.checkout == "other"
    check.assert_not_called()


@pytest.mark.asyncio
async def test_fix_check_runs_when_the_checkout_is_the_head(tmp_path: Path) -> None:
    head = _repo(tmp_path)
    host = _host(head=head)
    reviewer = _reviewer(host, resolve_fixed=True, checkout=tmp_path)
    with (
        patch("answerable.review.query", new_callable=AsyncMock,
              return_value=_answer({"summary": "ok", "findings": []})),
        patch.object(PRReviewer, "_check_fixed", new_callable=AsyncMock) as check,
    ):
        result = await reviewer.review(42)
    assert result.checkout == "head"
    check.assert_called_once()
