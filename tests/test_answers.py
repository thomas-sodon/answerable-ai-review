"""What the reply check counts as an answer, and whose."""

from __future__ import annotations

import itertools
import logging
import sys
import time
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from answerable import cli
from answerable.github import GitHubError
from answerable.markers import (
    _ALL_COMMENT_TERMINAL_MARKERS,
    _AUTO_RESOLVED_MARKER,
    _DEFECT_PERSISTS_MARKER,
)
from answerable.review import (
    _INLINE_ANSWER_HINT,
    _OVERFLOW_ACK_SENTINEL,
    ACK_NO_WRITE,
    REPLY_ANSWERS,
    REPLY_NO_ANSWER,
    REPLY_NO_ISSUE,
    REPLY_NO_REASON,
    REPLY_REOPENS,
    REPLY_UNFINISHED,
    OverflowFinding,
    PRReviewer,
    ReviewFinding,
    ReviewThread,
    UnrepliedComments,
    _has_verdict,
    _overflow_fingerprint,
    _read_reply,
)

# ------------------------------------------------------------------
# The words
# ------------------------------------------------------------------


@pytest.mark.parametrize("reply", [
    "fixed", "Fixed.", "Fixed!", "Fixed, thanks", "Fixed: the cache is cleared", "Fixed - was a typo",
    "**Fixed**", "- fixed",
    "fixed in abc1234", "Fixed in `abc1234`.", "**Fixed** in abc1234", "Fixed in 1234567",
    "Fixed in [abc1234](https://github.com/o/r/commit/abc1234)",
    "Fixed in https://github.com/o/r/commit/abc1234",
    "Fixed by #42 after the refactor", "fixed in PR #42", "Addressed in ddcf9a1 with your second option.",
    "Resolved by abc1234", "Applied in commit abc1234", "Fixed locally in abc1234", "Fixed automatically in abc1234",
    "Fixed in the latest push.",
    "Confirmed and fixed in 18db8dc, close to your version", "Agreed, fixed in abc1234",
    "Right. Fixed in abc1234", "Verified: fixed in abc1234", "Valid, and fixed in abc1234",
    "Thanks.\n\nFixed in abc1234.", "> is it?\n\nFixed in abc1234",
    "```\nx = 1\n```\nFixed in abc1234",
    # The explanation after the clause may hold any word.
    "Fixed in abc1234: it never checked for None, and can't now", "Fixed in abc1234. Was that not tested?",
    # A known miss: only the first clause is read.
    "Fixed in abc1234 — reverted in 9f8e7d6",
    "disputed: the caller holds the lock", "**Disputed:** the caller holds the lock",
    "Disputed — by design", "Disputed -- by design", "Disputed:\n\nThe caller holds the lock.",
    "Not a bug: callers always pass a list", "not a defect - by design", "false positive: guarded on line 12",
    "tracked in #12", "Tracked: #12", "tracked in o/r#12", "tracked in https://github.com/o/r/issues/12",
    "Tracked in [#12](https://github.com/o/r/issues/12)", "tracked in PROJ-12", "Tracked as issue #12",
    "Tracked by `PROJ-12`", "Tracked in #12. OK?",
])
def test_reply_states_an_answer(reply: str) -> None:
    assert _read_reply(reply) == REPLY_ANSWERS


@pytest.mark.parametrize("marker", _ALL_COMMENT_TERMINAL_MARKERS)
def test_remediation_phrases_still_answer(marker: str) -> None:
    assert _read_reply(f"{marker}12 and more text") == REPLY_ANSWERS
    assert _has_verdict(f"of-1a2b3c4d — {marker}12 and more text")


@pytest.mark.parametrize(("reply", "why"), [
    ("", REPLY_NO_ANSWER), ("ok", REPLY_NO_ANSWER), ("Done", REPLY_NO_ANSWER),
    ("Good catch, will fix", REPLY_NO_ANSWER), ("Why is this a bug?", REPLY_NO_ANSWER),
    ("Not fixed", REPLY_NO_ANSWER), ("I fixed it", REPLY_NO_ANSWER),
    ("will be fixed in abc1234", REPLY_NO_ANSWER), ("won't fix: too rare", REPLY_NO_ANSWER),
    ("we should track this in #12", REPLY_NO_ANSWER), ("see #12", REPLY_NO_ANSWER),
    ("> Fixed in abc1234", REPLY_NO_ANSWER), ("```\nfixed\n```", REPLY_NO_ANSWER),
    ("```\nfixed", REPLY_NO_ANSWER), ("~~~\n```\nfixed\n~~~", REPLY_NO_ANSWER),
    ("Could this be Tracked in #12?", REPLY_NO_ANSWER),
    ("resolved", REPLY_UNFINISHED), ("addressed", REPLY_UNFINISHED), ("fixed?", REPLY_UNFINISHED),
    ("fixed in abc1234?", REPLY_UNFINISHED), ("fixed by #50 once it merges", REPLY_UNFINISHED),
    ("Fixed, will push later", REPLY_UNFINISHED), ("Fixed in the next push", REPLY_UNFINISHED),
    ("Confirmed, and fixed in the next push", REPLY_UNFINISHED),
    ("fixed typo in the docs", REPLY_UNFINISHED), ("fixed in decaded", REPLY_UNFINISHED),
    ("fixed in abc1234 broke this path", REPLY_UNFINISHED), ("fixed by #50, not merged", REPLY_UNFINISHED),
    ("disputed", REPLY_NO_REASON), ("disputed:", REPLY_NO_REASON), ("Disputed: no", REPLY_NO_REASON),
    ("not a bug", REPLY_NO_REASON), ("not a bug-free path; investigating", REPLY_NO_REASON),
    ("disputed because the caller holds the lock", REPLY_NO_REASON), ("disputed:\n\n---\n", REPLY_NO_REASON),
    ("tracked", REPLY_NO_ISSUE), ("Tracked in the backlog", REPLY_NO_ISSUE),
    ("Tracked in #12?", REPLY_NO_ISSUE), ("Tracked in #", REPLY_NO_ISSUE),
])
def test_reply_states_no_answer(reply: str, why: str) -> None:
    assert _read_reply(reply) == why


def test_reopened_takes_an_answer_back() -> None:
    assert _read_reply("Reopened: fixed in abc1234 missed a path") == REPLY_REOPENS
    assert _read_reply("**Reopened**\n\nFixed in abc1234") == REPLY_REOPENS
    assert _read_reply("This was reopened") == REPLY_NO_ANSWER


@pytest.mark.parametrize(("text", "counts"), [
    ("disputed: the caller holds the lock", True),
    ("**Not a bug:** callers pass a list", True),
    ("false positive — guarded on line 12", True),
    ("tracked in PROJ-12", True),
    ("Tracked: o/r#12", True),
    ("disputed", False),
    ("disputed: no", False),
    ("tracked in the backlog", False),
    ("tracked in PROJ-12?", False),
    ("won't fix: too rare", False),
    ("not a bug-free path", False),
    ("fixed", False),
    ("is it disputed: the caller holds the lock", False),
])
def test_overflow_takes_the_same_words_for_disputed_and_tracked(text: str, counts: bool) -> None:
    assert _has_verdict(f"- of-1a2b3c4d — {text}") is counts
    assert _has_verdict(f"Re of-1a2b3c4d (`a.py:3`): {text}") is counts
    assert not _has_verdict(f"> of-1a2b3c4d — {text}")
    assert not _has_verdict(f"- of-1a2b3c4d **a.py:3** [bug] — T: {text}")


@pytest.mark.parametrize("start", [
    "", "- ", "fixed", "fixed in", "confirmed", "fixed in abc1234", "disputed", "disputed:", "tracked",
    "tracked in", "tracked in #12", "reopened",
])
@pytest.mark.parametrize("pad", [" ", "*", "_", "`", "[", "a", ".", "/", "- ", "\n", "\n> ", "`" * 3 + "\n"])
def test_long_replies_are_read_fast(start: str, pad: str) -> None:
    started = time.perf_counter()
    _read_reply(start + pad * 20_000 + "x")
    _has_verdict(f"of-1a2b3c4d — {start}" + pad.replace("\n", "") * 20_000 + "x")
    assert time.perf_counter() - started < 2


# ------------------------------------------------------------------
# Whose reply, and in what order
# ------------------------------------------------------------------

FINDING = "\U0001f41b **Cache key ignores tenant**\n\nd"
PERSISTS = f"{_DEFECT_PERSISTS_MARKER} in the current PR:\n\n{FINDING}"
AUTO = f"{_AUTO_RESOLVED_MARKER} in the current PR"
PERMISSIONS = {"owner": "admin", "dev": "write", "triager": "read", "stranger": "none"}


def _author(login: str | None) -> dict[str, str] | None:
    """GraphQL's form of *login*: a bot has no suffix, a deleted account is null."""
    if login is None:
        return None
    bot = login.endswith("[bot]")
    return {"__typename": "Bot" if bot else "User", "login": login.removesuffix("[bot]")}


def _node(
    *replies: tuple[str | None, str], root: str = FINDING, resolved: bool = False,
    resolved_by: str | None = None, association: str = "NONE",
) -> dict[str, Any]:
    return {
        "id": "T1", "isResolved": resolved, "isOutdated": False,
        # GitHub types every resolver as a user, and keeps a bot's suffix here.
        "resolvedBy": {"__typename": "User", "login": resolved_by} if resolved_by else None,
        "comments": {"nodes": [
            {"databaseId": 1, "path": "a.py", "line": 3, "body": root, "author": _author("github-actions[bot]")},
            *({"body": b, "author": _author(a), "authorAssociation": association} for a, b in replies),
        ]},
    }


def _host(*nodes: dict[str, Any]) -> MagicMock:
    host = MagicMock()
    host.get_pr_review_threads.return_value = list(nodes)
    host.get_pr_review_bodies.return_value = []
    host.get_pr_comments.return_value = []
    host.list_issues.return_value = []
    host.get_permission.side_effect = PERMISSIONS.__getitem__
    return host


def _why(node: dict[str, Any], **kwargs: Any) -> str | None:
    """Why the gate counts *node* as unanswered, or ``None``."""
    report = PRReviewer("o/r", code_host=_host(node), **kwargs).find_unreplied_comments(1)
    assert set(report.inline_notes) == {t.thread_id for t in report.inline}
    return report.inline_notes.get("T1")


FIX = "Fixed in abc1234."


@pytest.mark.parametrize(("node", "why"), [
    (_node(), "No one has replied."),
    (_node(("dev", "ok")), "The latest reply, by @dev, doesn't state an answer."),
    (_node(("dev", "fixed in the next push")), "@dev's reply starts like a fix, but reads as a plan"),
    (_node(("dev", "not a bug")), "@dev disputed it without a colon and a reason"),
    (_node(("dev", "tracked")), "@dev said it is tracked but named no issue."),
    (_node(("triager", FIX)), "@triager stated an answer but doesn't have write access"),
    (_node(("stranger", FIX)), "@stranger stated an answer but doesn't have write access"),
    (_node((None, FIX)), "@ghost stated an answer but doesn't have write access"),
    (_node(("app[bot]", FIX)), "@app[bot] stated an answer; bots count only if listed in trusted-bots."),
    (_node(("dev", FIX), ("github-actions[bot]", PERSISTS)), "The reviewer found it again"),
    (_node(("dev", FIX), ("github-actions[bot]", AUTO)), "The reviewer found it again, or resolved it"),
    (_node(("dev", FIX), ("github-actions[bot]", PERSISTS), ("dev", "ok")), "The latest reply, by @dev"),
    (_node(("dev", FIX), ("owner", "Reopened: still broken")), "@owner reopened it."),
    (_node(resolved=True, resolved_by="stranger"), "@stranger resolved it but doesn't have write access"),
    (_node(resolved=True), "It is resolved, but GitHub doesn't say by whom."),
    # A near miss is worth more than the chatter after it.
    (_node(("dev", "disputed"), ("dev", "thanks")), "@dev disputed it without a colon"),
])
def test_unanswered_thread_says_why(node: dict[str, Any], why: str) -> None:
    found = _why(node)
    assert found is not None
    assert found.startswith(why)


@pytest.mark.parametrize("node", [
    _node(("dev", FIX)),
    _node(("owner", "disputed: by design")),
    _node(("dev", FIX), ("dev", "Thanks!"), ("owner", "any news?")),
    _node(("github-actions[bot]", PERSISTS), ("dev", FIX)),
    _node(("github-actions[bot]", AUTO), ("dev", "tracked in #4")),
    _node(("dev", FIX), ("owner", "reopened"), ("dev", "tracked in #4")),
    _node(resolved=True, resolved_by="dev"),
    _node(resolved=True, resolved_by="github-actions[bot]"),
    _node(("dev", FIX), resolved=True, resolved_by="stranger"),
    _node(("dev", FIX), resolved=True),
    # The reviewer's note that it opened an issue leaves the dispute standing.
    _node(("dev", "Could not prove this defect."), ("github-actions[bot]", "Tracked in #9 — escalated")),
    # Not the reviewer's thread.
    _node(root="Is this right?"),
    _node(("github-actions[bot]", PERSISTS), root="Is this right?", resolved=True, resolved_by="dev"),
])
def test_answered_thread(node: dict[str, Any]) -> None:
    assert _why(node) is None


def test_someone_elses_thread_the_reviewer_reopened_needs_an_answer() -> None:
    assert _why(_node(("github-actions[bot]", PERSISTS), root="Is this right?")) is not None


@pytest.mark.parametrize(("who", "said"), [
    *itertools.product(
        ["stranger", "triager", None], [FIX, "Reopened", "ok", PERSISTS, AUTO, "disputed: not real at all"],
    ),
    # Not its markers: a bot's are taken for the reviewer's.
    *itertools.product(["app[bot]"], [FIX, "Reopened", "ok"]),
])
def test_outsiders_change_nothing(who: str | None, said: str) -> None:
    assert _why(_node((who, said))) is not None
    assert _why(_node(("dev", FIX), (who, said))) is None
    assert _why(_node((who, said), root="Is this right?")) is None


def test_author_association_is_not_write_access() -> None:
    assert _why(_node(("triager", FIX), association="MEMBER")) is not None
    assert _why(_node(("dev", FIX), association="NONE")) is None


@pytest.mark.parametrize("trusted", ["app", "app[bot]", "other, APP[bot]", "other app"])
def test_trusted_bots_may_answer(trusted: str) -> None:
    assert _why(_node(("app[bot]", FIX)), trusted_bots=trusted) is None
    assert _why(_node(("app[bot]", "ok")), trusted_bots=trusted) is not None


def test_a_person_named_like_a_trusted_bot_is_not_trusted() -> None:
    assert _why(_node(("stranger", FIX)), trusted_bots="stranger") is not None


def test_permissions_are_read_once_and_only_when_needed() -> None:
    host = _host(
        _node(("dev", FIX)), {**_node(("dev", FIX), ("dev", "Reopened"), ("dev", FIX)), "id": "T2"},
        {**_node(("triager", "ok"), ("stranger", "thanks")), "id": "T3"},
        {**_node(("triager", FIX), root="Is this right?"), "id": "T4"},
    )
    PRReviewer("o/r", code_host=host).find_unreplied_comments(1)
    host.get_permission.assert_called_once_with("dev")


def test_unreadable_permission_fails_the_check() -> None:
    host = _host(_node(("dev", FIX)))
    host.get_permission.side_effect = GitHubError("HTTP 403")
    with pytest.raises(GitHubError):
        PRReviewer("o/r", code_host=host).find_unreplied_comments(1)


@pytest.mark.parametrize(("reply", "association", "reopens"), [
    ("#1", "NONE", True), ("#1", "CONTRIBUTOR", True), ("#1", "MEMBER", False),
    ("tracked in PROJ-12", "COLLABORATOR", False), ("tracked in PROJ-12", "NONE", True),
])
def test_an_outsiders_issue_link_does_not_stop_a_bug_reopening_its_thread(
    reply: str, association: str, reopens: bool,
) -> None:
    host = _host(_node(("x", reply), association=association, resolved=True, resolved_by="dev"))
    bug = ReviewFinding(
        file="a.py", line=3, severity="bug", title="Cache key ignores tenant", description="d", fix_plan="",
    )
    result = PRReviewer("o/r", code_host=host).post_review(1, [bug], "s")
    assert (result.reopened == [bug]) is reopens
    assert (result.skipped == [bug]) is not reopens


# ------------------------------------------------------------------
# Overflow findings
# ------------------------------------------------------------------


def _finding(file: str, line: int, title: str = "Leak") -> ReviewFinding:
    return ReviewFinding(file=file, line=line, severity="bug", title=title, description="d", fix_plan="")


def _overflow_host(findings: list[ReviewFinding], *comments: tuple[str | None, str]) -> MagicMock:
    host = _host()
    body = PRReviewer("o/r", code_host=host)._build_review_payload(findings, {}, "s")["body"]
    host.get_pr_review_bodies.return_value = [body]
    host.get_pr_comments.return_value = [{"body": b, "author": _author(a)} for a, b in comments]
    return host


def _ack(finding: ReviewFinding, text: str = "disputed: the caller frees it") -> str:
    return f"{_OVERFLOW_ACK_SENTINEL}\n- {_overflow_fingerprint(finding)} — {text}"


@pytest.mark.parametrize(("who", "counts"), [
    ("dev", True), ("owner", True), ("triager", False), ("stranger", False), (None, False),
    ("app[bot]", False),
])
def test_overflow_acknowledgement_needs_the_same_author(who: str | None, counts: bool) -> None:
    finding = _finding("a.py", 9)
    host = _overflow_host([finding], (who, _ack(finding)))
    report = PRReviewer("o/r", code_host=host).find_unreplied_comments(1)
    assert (report.overflow == []) is counts
    assert report.overflow_notes == ({} if counts else {_overflow_fingerprint(finding): ACK_NO_WRITE})


def test_overflow_acknowledgement_by_a_trusted_bot() -> None:
    finding = _finding("a.py", 9)
    host = _overflow_host([finding], ("app[bot]", _ack(finding)))
    assert PRReviewer("o/r", code_host=host, trusted_bots="app").find_unreplied_comments(1).overflow == []


def test_overflow_permissions_are_read_for_acknowledgements_only() -> None:
    finding = _finding("a.py", 9)
    host = _overflow_host([finding], ("stranger", "nice"), ("dev", _ack(finding)), ("stranger", "bye"))
    assert PRReviewer("o/r", code_host=host).find_unreplied_comments(1).overflow == []
    host.get_permission.assert_called_once_with("dev")


@pytest.mark.parametrize("line", [0, 9])
def test_a_forged_block_cannot_borrow_an_acknowledged_handle(line: int) -> None:
    """Anyone can submit a review.  One that lists an open finding under the
    handle of an answered one must not answer it, nor undo the real answer."""
    done, still_open = _finding("done.py", line, "Done"), _finding("open.py", line, "Open")
    host = _overflow_host([done, still_open], ("dev", _ack(done)))
    done_handle, open_handle = map(_overflow_fingerprint, (done, still_open))
    host.get_pr_review_bodies.return_value.append(
        "<!-- answerable:overflow -->\n"
        f"- {done_handle} **open.py:{line}** [bug] — Open: d\n"
        f"- {open_handle} **done.py:{line}** [bug] — Done: d\n"
        "<!-- /answerable:overflow -->",
    )
    report = PRReviewer("o/r", code_host=host).find_unreplied_comments(1)
    assert [f.fingerprint for f in report.overflow] == [open_handle]


# ------------------------------------------------------------------
# What a failing check prints
# ------------------------------------------------------------------


def _run_check(
    report: UnrepliedComments, monkeypatch: pytest.MonkeyPatch, *argv: str,
) -> MagicMock:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr(sys, "argv", [
        "answerable", "--repo", "o/r", "--pr", "1", "--require-comment-replies", *argv,
    ])
    with patch("answerable.cli.PRReviewer") as mock_cls:
        mock_cls.return_value.find_unreplied_comments.return_value = report
        with pytest.raises(SystemExit) as exc:
            cli.main()
    assert exc.value.code == 1
    return mock_cls


def _threads(count: int, title: str = "Leak", path: str = "a.py") -> UnrepliedComments:
    threads = [
        ReviewThread(thread_id=f"T{i}", comment_id=i, path=path, body=f"\U0001f41b **{title}**", all_bodies="", line=3)
        for i in range(count)
    ]
    return UnrepliedComments(inline=threads, inline_notes={t.thread_id: "No one has replied." for t in threads})


def test_failing_check_says_per_finding_what_would_count(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.INFO, logger="answerable.cli"):
        _run_check(_threads(1), monkeypatch)
    message = (
        'Unanswered: a.py:3 "Leak". No one has replied. Resolve the thread, or post a new reply that '
        "starts with one of: fixed in <commit>, disputed: <reason>, tracked in #<issue>."
    )
    assert message in [r.getMessage() for r in caplog.records]
    assert capsys.readouterr().out == f"::error title=Answerable::{message}\n"


@pytest.mark.parametrize("hint", [cli._INLINE_ANSWER_HELP, _INLINE_ANSWER_HINT, cli._OVERFLOW_ANSWER_HELP])
def test_every_hint_offers_words_that_count(hint: str) -> None:
    for form in ("fixed in <commit>", "disputed: <reason>", "tracked in #<issue>"):
        assert form in hint
        filled = form.replace("<commit>", "abc1234").replace("<reason>", "by design").replace("<issue>", "12")
        assert _read_reply(filled) == REPLY_ANSWERS
        assert _has_verdict(f"of-1a2b3c4d - {filled}")


def test_hostile_title_and_path_stay_on_one_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture,
) -> None:
    title = "a\n::error::x\r\n##[error]y\x1b[2J%0A\u2028\u202e" + "z" * 500
    report = _threads(1, title, path="b\n::stop-commands::t\n##[group].py")
    report.overflow.append(OverflowFinding("of-1a2b3c4d", "c\n::error::.py", 1, "bug", title, "d"))
    with caplog.at_level(logging.INFO, logger="answerable.cli"):
        _run_check(report, monkeypatch)
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 3
    assert all(line.startswith("::error title=Answerable::") for line in lines)
    for record in caplog.records:
        message = record.getMessage()
        assert len(message.splitlines()) == 1 and "##[" not in message and "\x1b" not in message
        assert "z" * 121 not in message


@pytest.mark.parametrize(("inline", "overflow", "annotated"), [(10, 0, 10), (11, 0, 10), (30, 1, 10), (8, 1, 10)])
def test_annotations_are_capped(
    inline: int, overflow: int, annotated: int,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture,
) -> None:
    report = _threads(inline)
    report.overflow = [OverflowFinding("of-1a2b3c4d", "c.py", 1, "bug", "t", "d")] * overflow
    with caplog.at_level(logging.INFO, logger="answerable.cli"):
        _run_check(report, monkeypatch)
    out = capsys.readouterr().out
    assert out.count("::error") == annotated
    assert sum(r.getMessage().startswith("Unanswered: ") for r in caplog.records) == inline + overflow
    left = inline + overflow - (out.count("Unanswered: "))
    assert (f"{left} more unanswered finding(s): see the log." in out) is (left > 0)


def test_unreadable_permission_is_annotated(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr(sys, "argv", ["answerable", "--repo", "o/r", "--pr", "1", "--require-comment-replies"])
    with patch("answerable.cli.PRReviewer") as mock_cls:
        mock_cls.return_value.find_unreplied_comments.side_effect = GitHubError("Could not read @x's permission\ncmd")
        with pytest.raises(SystemExit) as exc:
            cli.main()
    assert exc.value.code == 1
    assert "::error title=Answerable::Reply-coverage check failed: Could not read @x's permission\n" in (
        capsys.readouterr().out
    )


def test_trusted_bots_reach_the_reviewer_from_the_action(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_cls = _run_check(_threads(1), monkeypatch, "--trusted-bots", "a[bot],b")
    assert mock_cls.call_args.kwargs["trusted_bots"] == "a[bot],b"
    action = (cli.Path(__file__).resolve().parent.parent / "action.yml").read_text(encoding="utf-8")
    assert "INPUT_TRUSTED_BOTS: ${{ inputs.trusted-bots }}" in action
    assert '[ -n "$INPUT_TRUSTED_BOTS" ] && args+=(--trusted-bots "$INPUT_TRUSTED_BOTS")' in action
