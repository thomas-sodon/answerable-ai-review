"""What the reply check counts as an answer, and whose."""

from __future__ import annotations

import asyncio
import itertools
import logging
import sys
import time
from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from hosts import trusted, written

from answerable import cli
from answerable.answers import MAX_PERMISSION_LOOKUPS, CanAnswer
from answerable.github import GitHubError, ReviewRecord
from answerable.identity import Actor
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
    REPLY_NO_COMMIT,
    REPLY_NO_ISSUE,
    REPLY_NO_REASON,
    REPLY_REOPENS,
    REPLY_UNFINISHED,
    OverflowFinding,
    PostReviewResult,
    PRReviewer,
    ReviewFinding,
    ReviewResult,
    ReviewThread,
    UnrepliedComments,
    _has_verdict,
    _overflow_fingerprint,
    _parse_overflow_ack,
    _read_reply,
)
from answerable.sdk import QueryResult, QueryUsage
from answerable.settings import Settings

# ------------------------------------------------------------------
# The words
# ------------------------------------------------------------------


@pytest.mark.parametrize("reply", [
    "fixed", "Fixed.", "Fixed!", "Fixed, thanks", "Fixed: the cache is cleared", "Fixed - was a typo",
    "**Fixed**", "- fixed", "1. Fixed in abc1234", "- [x] Fixed in abc1234", "## Fixed in abc1234",
    "\u2705 Fixed in abc1234", "**\u2714\ufe0f Fixed** in abc1234", ":white_check_mark: fixed in abc1234",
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
    "Fixed in abc1234, not just for the list view but for the grid too", "Fixed: the old `a ? b : c` is gone",
    # A fix that names its commit may start a later sentence.
    "Good catch! Fixed in abc1234.", "Confirmed: the key omits `a.b`. Fixed in abc1234 as you suggest.",
    # Text in a list, below a comment or after one that is never closed is prose.
    "- done:\n\n    Fixed in abc1234", "<!-- bot -->\nFixed in abc1234", "<!-- a\nb --> Fixed in abc1234",
    "We emit <!-- here\n\nFixed in abc1234", "```\n<!--\n```\nFixed in abc1234",
    "It is long\n    and wraps.\nFixed in abc1234",
    "disputed: the caller holds the lock", "**Disputed:** the caller holds the lock",
    "Disputed — by design", "Disputed -- by design", "Disputed:\n\nThe caller holds the lock.",
    "Disputed:\n- the caller holds the lock", "disputed: intentional", "disputed: `x?.y` is always set",
    "disputed: 呼び出し元がロックを保持しています", "disputed: 设计如此", "disputed: see <https://example.com/why>",
    "Disputed: the caller holds the lock. Is that fine with you?",
    "disputed: by design, see https://example.com/?q=1 for why",
    "Not a bug: callers always pass a list", "not a defect - by design", "false positive: guarded on line 12",
    "tracked in #12", "Tracked: #12", "tracked in o/r#12", "tracked in https://github.com/o/r/issues/12",
    "Tracked in [#12](https://github.com/o/r/issues/12)", "tracked in PROJ-12", "Tracked as issue #12",
    "Fixed in abc1234: didn't handle None before",
    "Fixed automatically in abc1234 - the guard is not needed any more",
    "Fixed locally with implementation-plan context. The list is not empty any more, so it never divides by zero.",
    "Fixed in abc1234. It still returns None for an empty key, as documented.",
    "Fixed in abc1234: the cache was still open after a reload", "Tracked by `PROJ-12`", "Tracked in #12. OK?",
    "_Tracked in #12_", "(Tracked in #12)", "Tracked in <#12>", "Tracked in `https://github.com/o/r/issues/12`.", "Tracked in [https://github.com/o/r/issues/12]",
    "Tracked in [Why is the cache slow?](https://github.com/o/r/issues/12)", "- ```\n  npm test\n\nFixed in abc1234.", "Tracked in [**PROJ-12**]",
    "Tracked: [[#12]](https://github.com/o/r/issues/12)", "Tracked in [[PROJ-12] cache bug](https://example.com/12)", "Tracked in [the cache issue](https://github.com/o/r/issues/12)",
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
    # Shown as code, or not shown at all.
    ("Reply like this:\n\n    fixed in abc1234\n", REPLY_NO_ANSWER),
    ("1. Say:\n\n    ```\n    fixed in abc1234\n    ```", REPLY_NO_ANSWER),
    ("- ```\n  fixed in abc1234\n  ```", REPLY_NO_ANSWER), ("```\nx\n```\n    fixed in abc1234", REPLY_NO_ANSWER),
    ("Tracked in [#12?](https://github.com/o/r/issues/12)", REPLY_NO_ISSUE),
    ("Tracked in [PROJ-12, right?](https://example.com/PROJ-12)", REPLY_NO_ISSUE), ("_Tracked in #12?_", REPLY_NO_ISSUE),
    ("- ```\nnpm test\n```\nfixed in abc1234\n```", REPLY_NO_ANSWER),
    ("Tracked in [the backlog], see [#12](https://github.com/o/r/issues/12)", REPLY_NO_ISSUE), ("```\n```python\nfixed in abc1234\n```", REPLY_NO_ANSWER),
    ("<!--\nfixed in abc1234\n-->\nlooking", REPLY_NO_ANSWER), ("<!-- tracked in #12 -->", REPLY_NO_ANSWER),
    ("<!--\nfixed in abc1234", REPLY_NO_ANSWER), ("- [ ] fixed in abc1234", REPLY_NO_ANSWER),
    # Not the start of a sentence, or no commit named there.
    ("Say e.g. fixed in abc1234", REPLY_NO_ANSWER), ("Say `Thanks. Fixed in abc1234`", REPLY_NO_ANSWER),
    ("OK. Fixed.", REPLY_NO_ANSWER),
    ("I checked. Could not prove this defect.", REPLY_NO_ANSWER),
    ("Could not prove this defect is gone, can you?", REPLY_NO_ANSWER),
    ("resolved", REPLY_NO_COMMIT), ("addressed", REPLY_NO_COMMIT), ("fixed?", REPLY_NO_COMMIT),
    ("fixed in abc1234?", REPLY_UNFINISHED), ("fixed by #50 once it merges", REPLY_UNFINISHED),
    ("Fixed, will push later", REPLY_UNFINISHED), ("Fixed in the next push", REPLY_NO_COMMIT),
    ("Confirmed, and fixed in the next push", REPLY_NO_COMMIT),
    ("fixed typo in the docs", REPLY_NO_COMMIT), ("fixed in decaded", REPLY_NO_COMMIT),
    ("Fixed: not yet", REPLY_UNFINISHED), ("Fixed: will push tomorrow", REPLY_UNFINISHED),
    ("fixed: TODO", REPLY_UNFINISHED), ("Fixed - once CI passes", REPLY_UNFINISHED),
    ("fixed by #50 — once it merges", REPLY_UNFINISHED), ("Fixed automatically in abc1234: reverted in 9f8e7d6", REPLY_UNFINISHED),
    ("Fixed automatically in abc1234 once it merges", REPLY_UNFINISHED),
    ("Fixed automatically in abc1234, not merged yet", REPLY_UNFINISHED),
    ("Fixed automatically in abc1234: still broken", REPLY_UNFINISHED),
    ("Fixed automatically, not merged yet", REPLY_NO_COMMIT),
    ("Fixed locally with implementation-plan context. Not pushed yet.", REPLY_NO_COMMIT),
    ("Fixed. Reverted in 9f8e7d6", REPLY_UNFINISHED),
    ("Fixed in abc1234: still broken", REPLY_UNFINISHED), ("Fixed in abc1234 - it's still failing", REPLY_UNFINISHED),
    ("Fixed in abc1234, but still broken", REPLY_UNFINISHED), ("Fixed in abc1234. It still happens on reload.", REPLY_UNFINISHED),
    ("Fixed in abc1234: but that didn't work", REPLY_UNFINISHED), ("Fixed in abc1234: incomplete", REPLY_UNFINISHED),
    ("Fixed in abc1234 - reverted in 9f8e7d6", REPLY_UNFINISHED), ("Fixed: is it?", REPLY_UNFINISHED),
    ("Thanks! Fixed in abc1234, not pushed", REPLY_UNFINISHED),
    ("fixed in abc1234 broke this path", REPLY_UNFINISHED), ("fixed by #50, not merged", REPLY_UNFINISHED),
    ("disputed", REPLY_NO_REASON), ("disputed:", REPLY_NO_REASON), ("Disputed: no", REPLY_NO_REASON),
    ("not a bug", REPLY_NO_REASON), ("not a bug-free path; investigating", REPLY_NO_REASON),
    ("disputed because the caller holds the lock", REPLY_NO_REASON), ("disputed:\n\n---\n", REPLY_NO_REASON),
    ("Fixed in https://github.com/o/r/commit/abc1234?", REPLY_UNFINISHED),
    ("Tracked in https://github.com/o/r/issues/12?", REPLY_NO_ISSUE),
    ("Not a bug - is it?", REPLY_NO_REASON), ("Not a bug: what do you think?", REPLY_NO_REASON),
    ("You can answer like this:\n\ndisputed: <reason>\n\nThanks!", REPLY_NO_REASON),
    ("- disputed:\n- the next point", REPLY_NO_REASON), ("disputed:\n\nfixed typo in docs", REPLY_NO_REASON),
    ("disputed: 不是", REPLY_NO_REASON), ("disputed: no\n\nSee you tomorrow", REPLY_NO_REASON),
    ("tracked", REPLY_NO_ISSUE), ("Tracked in the backlog", REPLY_NO_ISSUE),
    ("Tracked in #12?", REPLY_NO_ISSUE), ("Tracked in #", REPLY_NO_ISSUE),
])
def test_reply_states_no_answer(reply: str, why: str) -> None:
    assert _read_reply(reply) == why


@pytest.mark.parametrize("bullet", ["- ", "* ", "1. ", ""])
def test_pasted_instructions_are_no_answer(bullet: str) -> None:
    forms = ("fixed in <commit>", "disputed: <reason>", "tracked in #<issue>")
    pasted = "Please resolve it or reply with one of:\n\n" + "\n".join(bullet + form for form in forms)
    assert _read_reply(pasted) != REPLY_ANSWERS
    assert _read_reply(_INLINE_ANSWER_HINT) != REPLY_ANSWERS


@pytest.mark.parametrize(("reply", "reopens"), [
    ("Reopened", True), ("Reopened.", True), ("Reopened this: still broken", True),
    ("Reopened because it still fails", True), ("- **Reopened** — still broken", True),
    ("Reopened the connection after the timeout so it can't leak.", False),
    ("Reopened #12 to track this", False),
])
def test_only_reopening_the_finding_takes_an_answer_back(reply: str, reopens: bool) -> None:
    assert _read_reply(f"Fixed in abc1234.\n\n{reply}") == (REPLY_REOPENS if reopens else REPLY_ANSWERS)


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
    ("disputed: <reason>", False),
    ("not a bug - is it really?", False),
    ("disputed: intentional", True),
    ("Tracked in #", False),
    ("not Tracked in #12 at all", False),
    ("Tracked in #12?", False),
    ("Fixed automatically?", False),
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
    "tracked in", "tracked in #12", "reopened", "<!--", "<!-- -->", "x. Fixed in #1?", "# 1. [x] ",
])
@pytest.mark.parametrize("pad", [" ", "*", "_", "`", "[", "a", ".", "/", "- ", "\n", "\n> ", "`" * 3 + "\n", "<!--", "<!---->", "<", ". A",
    "! Fixed in #1?", "\u2705", "\n    "])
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
REVIEWER = Actor("github-actions[bot]", True)
PR_AUTHOR = Actor("pr-author", False)


def _author(login: str | None) -> dict[str, str] | None:
    """GraphQL's form of *login*: a bot has no suffix, a deleted account is null."""
    if login is None:
        return None
    bot = login.endswith("[bot]")
    return {"__typename": "Bot" if bot else "User", "login": login.removesuffix("[bot]")}


def _node(
    *replies: tuple[str | None, str], root: str = FINDING, resolved: bool = False,
    resolved_by: str | None = None, by: str = "github-actions[bot]", thread_id: str = "T1",
) -> dict[str, Any]:
    return {
        "id": thread_id, "isResolved": resolved, "isOutdated": False,
        # GitHub types every resolver as a user, and keeps a bot's suffix here.
        "resolvedBy": {"__typename": "User", "login": resolved_by} if resolved_by else None,
        "comments": {"nodes": [
            {"databaseId": 1, "path": "a.py", "line": 3, "body": root, "author": _author(by)},
            *({"body": b, "author": _author(a)} for a, b in replies),
        ]},
    }


def _host(*nodes: dict[str, Any]) -> MagicMock:
    host = MagicMock()
    host.get_pr_review_threads.return_value = list(nodes)
    host.get_pr_review_bodies.return_value = []
    host.get_pr_comments.return_value = []
    host.list_issues.return_value = []
    host.get_permission.side_effect = PERMISSIONS.__getitem__
    # The reviewer posts as github-actions[bot]; the PR's author is someone else.
    return trusted(host, reviewer=REVIEWER, pr_author=PR_AUTHOR)


def _why(node: dict[str, Any], **kwargs: Any) -> str | None:
    """Why the gate counts *node* as unanswered, or ``None``."""
    report = PRReviewer("o/r", code_host=_host(node), **kwargs).find_unreplied_comments(1)
    assert set(report.inline_notes) == {t.thread_id for t in report.inline}
    return report.inline_notes.get("T1")


FIX = "Fixed in abc1234."


@pytest.mark.parametrize(("node", "why"), [
    (_node(), "No one has replied."),
    (_node(("dev", "ok")), "The latest reply, by @dev, has no line that starts with an answer."),
    (_node(("dev", "fixed in the next push")), "@dev's reply starts like a fix but names no commit"),
    (_node(("dev", "fixed in abc1234, not merged")), "@dev's reply says it is fixed, but a question mark or a word"),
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
    (_node(resolved=True, resolved_by="app[bot]"), "@app[bot] resolved it; bots count only if listed"),
    (_node(("app[bot]", AUTO), resolved=True, resolved_by="app[bot]"), "@app[bot] resolved it; bots count only"),
    (_node(("github-actions[bot]", PERSISTS), root="Is this right?", resolved=True, resolved_by="app[bot]"),
     "@app[bot] resolved it; bots count only"),
    (_node(("github-actions[bot]", PERSISTS), ("app[bot]", PERSISTS), root="Is this right?", resolved=True,
           resolved_by="app[bot]"), "@app[bot] resolved it; bots count only"),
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
    # The reviewer resolved a thread someone else started, after reopening it.
    _node(("github-actions[bot]", PERSISTS), ("github-actions[bot]", AUTO), root="Is this right?", by="dev",
          resolved=True, resolved_by="github-actions[bot]"),
])
def test_answered_thread(node: dict[str, Any]) -> None:
    assert _why(node) is None


def test_a_trusted_bot_may_resolve_a_thread() -> None:
    reviewer = PRReviewer("o/r", code_host=_host(), trusted_bots="app")
    (thread,) = reviewer._parse_review_threads([_node(resolved=True, resolved_by="app[bot]")])
    assert reviewer._unanswered_reason(thread) is None


def test_someone_elses_thread_the_reviewer_reopened_needs_an_answer() -> None:
    assert _why(_node(("github-actions[bot]", PERSISTS), root="Is this right?")) is not None
    # Its author deleted the comment that started it.
    assert _why(_node(root=PERSISTS)) == "No one has replied."
    # Anyone's: a root that starts like a reviewer note is read as one (D1).
    assert _why(_node(root=PERSISTS, by="stranger")) == "No one has replied."


@pytest.mark.parametrize(("who", "said"), [
    *itertools.product(
        ["stranger", "triager", None], [FIX, "Reopened", "ok", PERSISTS, AUTO, "disputed: not real at all"],
    ),
    # Not its markers: a bot's are taken for the reviewer's.
    *itertools.product(["app[bot]"], [FIX, "Reopened", "ok"]),
])
def test_outsiders_change_nothing(who: str | None, said: str) -> None:
    assert _why(_node((who, said))) is not None
    # Anyone's copy of a reviewer note is read as the note, so it undoes an
    # answer and makes any thread need one (D1's copy reset; stricter, P1).
    copy = said in (PERSISTS, AUTO)
    assert (_why(_node(("dev", FIX), (who, said))) is None) is not copy
    assert (_why(_node((who, said), root="Is this right?")) is None) is not copy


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


# ------------------------------------------------------------------
# What outsiders can make a review do
# ------------------------------------------------------------------

DISPUTE = "Could not prove this defect."
BUG = ReviewFinding(
    file="a.py", line=3, severity="bug", title="Cache key ignores tenant", description="d", fix_plan="",
)
NIT = replace(BUG, severity="nit")


def _live_host(*nodes: dict[str, Any]) -> MagicMock:
    """A host that keeps what the reviewer does to the threads."""
    host = _host(*nodes)
    by_comment = {1: nodes[0]}

    def reply(pr: int, comment_id: int, body: str) -> bool:
        by_comment[comment_id]["comments"]["nodes"].append(
            {"body": body, "author": _author("github-actions[bot]")},
        )
        return True

    def unresolve(thread_id: str) -> bool:
        (node,) = (n for n in nodes if n["id"] == thread_id)
        node.update(isResolved=False, resolvedBy=None)
        return True

    threads = host.get_pr_review_threads.return_value

    def post(pr: int, payload: dict[str, Any]) -> None:
        # Each inline comment starts a thread of the reviewer's.
        for c in payload.get("comments", []):
            threads.append({
                "id": f"N{len(threads)}", "isResolved": False, "isOutdated": False, "resolvedBy": None,
                "comments": {"nodes": [{
                    "databaseId": 100 + len(threads), "path": c["path"], "line": c.get("line"),
                    "body": c["body"], "author": _author("github-actions[bot]"),
                }]},
            })

    host.reply_to_review_comment.side_effect = reply
    host.unresolve_review_thread.side_effect = unresolve
    host.post_pr_review.side_effect = post
    host.create_issue.return_value = 9
    return host


def _review(host: MagicMock, finding: ReviewFinding = BUG, **kwargs: Any) -> PostReviewResult:
    return PRReviewer("o/r", code_host=host, **kwargs).post_review(1, [finding], "s")


def _unanswered(host: MagicMock, **kwargs: Any) -> bool:
    return bool(PRReviewer("o/r", code_host=host, **kwargs).find_unreplied_comments(1).inline)


@pytest.mark.parametrize("trusted", ["", "github-actions"])
@pytest.mark.parametrize("who", ["stranger", "triager", "app[bot]", None])
def test_an_outsiders_dispute_opens_no_issue(who: str | None, trusted: str) -> None:
    node = _node((who, DISPUTE))
    host = _live_host(node)
    assert _unanswered(host, trusted_bots=trusted)
    result = _review(host, trusted_bots=trusted)
    assert (result.skipped, result.disputed) == ([BUG], [])
    host.create_issue.assert_not_called()
    assert _unanswered(host, trusted_bots=trusted)
    # Nor does it keep the bug from reopening the thread later.
    node.update(isResolved=True, resolvedBy=_author("dev"))
    assert _review(host, trusted_bots=trusted).reopened == [BUG]
    assert _unanswered(host, trusted_bots=trusted)


@pytest.mark.parametrize("replies", [
    [("dev", DISPUTE)], [("dev", DISPUTE), ("stranger", "Nonsense")], [("dev", DISPUTE), ("app[bot]", "Hi")],
])
def test_a_dispute_by_someone_who_can_answer_opens_an_issue(replies: list[tuple[str | None, str]]) -> None:
    node = _node(*replies)
    host = _live_host(node)
    assert _review(host).disputed == [BUG]
    assert node["comments"]["nodes"][-1]["body"].startswith("Tracked in #9 ")
    assert not _unanswered(host)
    # The reviewer's own link holds the bug back, trusted bot or not.
    node.update(isResolved=True, resolvedBy=_author("dev"))
    assert _review(host).skipped == [BUG]
    host.create_issue.assert_called_once()


@pytest.mark.parametrize("replies", [
    [("dev", DISPUTE), ("dev", "Looking again")],
    [("dev", DISPUTE), ("github-actions[bot]", PERSISTS)],
    # Escalation and the reply check go by one rule: the phrase starts a line.
    [("dev", "I checked. " + DISPUTE)],
])
def test_a_dispute_that_no_longer_stands_opens_no_issue(replies: list[tuple[str | None, str]]) -> None:
    host = _live_host(_node(*replies))
    assert _review(host).disputed == []


def test_a_review_survives_an_unreadable_permission(caplog: pytest.LogCaptureFixture) -> None:
    host = _live_host(_node(("dev", DISPUTE)))
    host.get_permission.side_effect = GitHubError("Could not read @dev's permission")
    result = _review(host)
    assert (result.disputed, result.skipped) == ([], [BUG])
    assert caplog.text.count("Could not read @dev's permission") == 1
    # A link that can't be checked doesn't hide the bug.
    host = _live_host(_node(("dev", "tracked in #4"), resolved=True, resolved_by="dev"))
    host.get_permission.side_effect = GitHubError("HTTP 403")
    assert _review(host).reopened == [BUG]
    # Nor does it let the fix check resolve a thread that an issue may track.
    reviewer = PRReviewer("o/r", code_host=host)
    host.get_pr_review_threads.return_value = [_node(("dev", "tracked in #4"))]
    (thread,) = reviewer._parse_review_threads(host.get_pr_review_threads(1))
    assert not reviewer._is_fix_candidate(thread)


@pytest.mark.parametrize("reply", ["tracked in #1", "tracked in PROJ-12", "Tracked: https://example.com/browse/12"])
@pytest.mark.parametrize(("who", "reopens"), [
    ("dev", False), ("triager", True), ("stranger", True), (None, True), ("app[bot]", True),
])
def test_whose_issue_link_stops_a_bug_reopening_its_thread(who: str | None, reopens: bool, reply: str) -> None:
    host = _live_host(_node((who, reply), resolved=True, resolved_by="dev"))
    result = _review(host)
    assert (result.reopened, result.skipped) == (([BUG], []) if reopens else ([], [BUG]))
    assert _unanswered(host) is reopens


def test_a_quoted_issue_link_is_not_the_authors() -> None:
    host = _live_host(_node(("dev", "> Tracked in #1\n\nThat one is unrelated."), resolved=True, resolved_by="dev"))
    assert _review(host).reopened == [BUG]


@pytest.mark.parametrize("reply", ["see #1", "Fixed by #1", "Fixed in abc1234. The other callers are tracked in #1."])
def test_only_naming_an_issue_does_not_stop_a_bug_reopening_its_thread(reply: str) -> None:
    host = _live_host(_node(("dev", reply), resolved=True, resolved_by="dev"))
    assert _review(host).reopened == [BUG]


@pytest.mark.parametrize(("reply", "candidate"), [
    ("Fixed in abc1234, the same way as #1.", True), ("Tracked in #1", False), ("tracked in PROJ-12", False),
])
def test_a_fixed_thread_that_only_names_an_issue_can_be_resolved(reply: str, candidate: bool) -> None:
    host = _live_host(_node(("dev", reply), root=f"{FINDING}\n\nThe TODO for #1 is stale."))
    reviewer = PRReviewer("o/r", code_host=host)
    (thread,) = reviewer._parse_review_threads(host.get_pr_review_threads(1))
    assert reviewer._is_fix_candidate(thread) is candidate


def test_a_trusted_bots_issue_link_counts() -> None:
    host = _live_host(_node(("app[bot]", "Tracked in #1"), resolved=True, resolved_by="dev"))
    assert _review(host, trusted_bots="app").skipped == [BUG]


PLANTED = "**Cache key ignores tenant** maybe?"


@pytest.mark.parametrize(("node", "finding", "posted"), [
    (_node(root=PLANTED, by="stranger"), BUG, True),
    (_node(root=PLANTED, by="stranger"), NIT, True),
    (_node(root=FINDING, by="stranger"), BUG, True),  # its author could delete it
    (_node(("stranger", PERSISTS), root=PLANTED, by="stranger"), BUG, True),
    (_node(root=PLANTED, by="stranger", resolved=True, resolved_by="stranger"), NIT, True),
    # Someone else's open thread holds no finding back, whoever wrote it and
    # whatever the reviewer replied there (D6/D7, P4: 0.3.0 held these three).
    (_node(("github-actions[bot]", PERSISTS), root=PLANTED, by="stranger"), BUG, True),
    (_node(root=PLANTED, by="dev"), BUG, True),
    (_node(root=PLANTED, by="app[bot]"), BUG, True),
    # The reviewer's own open thread does.
    (_node(), BUG, False),
])
def test_an_outsiders_open_thread_holds_no_finding_back(
    node: dict[str, Any], finding: ReviewFinding, posted: bool,
) -> None:
    result = _review(_host(node), finding)
    assert (result.posted, result.skipped) == (([finding], []) if posted else ([], [finding]))


def test_an_outsiders_thread_does_not_take_the_place_of_the_reviewers() -> None:
    planted, own = _node(root=PLANTED, by="stranger"), _node(thread_id="T2")
    assert _review(_host(planted, own)).skipped == [BUG]


def test_a_bug_reopens_an_outsiders_resolved_thread_whatever_it_links() -> None:
    host = _live_host(_node(root=f"Tracked in #1\n\n{PLANTED}", by="stranger", resolved=True, resolved_by="stranger"))
    # Someone else's thread is never reopened: the bug is posted (D7).
    result = _review(host)
    assert (result.reopened, result.posted) == ([], [BUG])
    assert _unanswered(host)


@pytest.mark.parametrize(("by", "severity", "kept"), [
    # A person's comment holds a nit only, and only a writer's (rule (b), P4):
    # 0.3.0 dropped the last two.
    ("stranger", "bug", True), ("stranger", "nit", True), ("dev", "bug", True),
])
def test_dedupe_keeps_a_bug_that_only_an_outsiders_open_thread_raises(by: str, severity: str, kept: bool) -> None:
    host = _host(_node(root="The tenant is missing from the key", by=by))
    host.get_pr_comment_bodies.return_value = []
    finding = replace(BUG, severity=severity)
    result = ReviewResult(findings=[finding])
    answer = QueryResult(response='{"duplicates": [{"id": 0, "existing": "T0"}]}', usage=QueryUsage())
    with patch("answerable.review.query", new_callable=AsyncMock, return_value=answer):
        asyncio.run(PRReviewer("o/r", code_host=host)._dedupe(1, result))
    assert (result.findings == [finding]) is kept
    assert (len(result.duplicates) == 1) is not kept


@pytest.mark.parametrize(("replies", "resolved_by", "reopens"), [
    ([("dev", "disputed: by design")], "stranger", False),
    ([("dev", "disputed: by design")], "app[bot]", False),
    ([("dev", "disputed: by design")], None, False),
    ([("dev", "disputed: by design")], "dev", True),  # a new decision, like any resolve
    ([("dev", "disputed: by design"), ("dev", "Reopened")], "stranger", True),
    ([("stranger", "disputed: by design")], "stranger", True),
    ([], "stranger", True),
])
def test_an_outsiders_resolve_does_not_undo_an_answer(
    replies: list[tuple[str | None, str]], resolved_by: str | None, reopens: bool,
) -> None:
    host = _live_host(_node(*replies, resolved=True, resolved_by=resolved_by))
    result = _review(host)
    assert (result.reopened, result.skipped) == (([BUG], []) if reopens else ([], [BUG]))
    assert _unanswered(host) is reopens


@pytest.mark.parametrize("outdated", [False, True], ids=["current", "outdated"])
@pytest.mark.parametrize("resolved_by", ["stranger", "triager", "app[bot]", None])
def test_an_outsiders_resolve_does_not_undo_a_writers_dispute(outdated: bool, resolved_by: str | None) -> None:
    # The writer's "Could not prove" still stands, so the thread is judged as
    # the open thread it was (D8 case 1), and a bug found again there is
    # escalated as on that open thread (D-4): one issue and the reviewer's
    # "Tracked in #N" reply, no reopen, and both checks pass.  Reopening it
    # would undo the answer; holding it silently would file no issue.
    node = _node(("dev", DISPUTE), resolved=True, resolved_by=resolved_by)
    node["isOutdated"] = outdated
    host = _live_host(node)
    result = _review(host)
    assert (result.disputed, result.reopened, result.skipped, result.posted) == ([BUG], [], [], [])
    host.create_issue.assert_called_once()
    host.unresolve_review_thread.assert_not_called()
    (body,) = [c.args[2] for c in host.reply_to_review_comment.call_args_list]
    assert body.startswith("Tracked in #9")
    assert node["isResolved"]
    assert not _unanswered(host)
    # The next run: the reviewer's own "Tracked in #9" reply holds it (c).
    again = _review(host)
    assert (again.skipped, again.reopened, again.posted, again.audited) == ([BUG], [], [], [])
    host.create_issue.assert_called_once()


@pytest.mark.parametrize("outdated", [False, True], ids=["current", "outdated"])
def test_an_outsiders_resolve_of_a_writers_dispute_escalates_as_the_open_thread(outdated: bool) -> None:
    # The same history on the thread left open, for comparison.
    node = _node(("dev", DISPUTE))
    node["isOutdated"] = outdated
    open_host = _live_host(node)
    resolved = _node(("dev", DISPUTE), resolved=True, resolved_by="stranger")
    resolved["isOutdated"] = outdated
    resolved_host = _live_host(resolved)
    assert _review(open_host).disputed == _review(resolved_host).disputed == [BUG]
    open_host.unresolve_review_thread.assert_not_called()
    resolved_host.unresolve_review_thread.assert_not_called()


@pytest.mark.parametrize("outdated", [False, True], ids=["current", "outdated"])
def test_a_writers_dispute_resolved_by_an_outsider_whose_issue_cannot_be_filed(outdated: bool) -> None:
    # As on the open thread (D-4): the current one still holds the bug by
    # rule (a); the outdated one holds no bug, so the bug reopens it.
    node = _node(("dev", DISPUTE), resolved=True, resolved_by="stranger")
    node["isOutdated"] = outdated
    host = _live_host(node)
    host.create_issue.return_value = None
    result = _review(host)
    host.create_issue.assert_called_once()
    assert result.disputed == []
    assert (result.reopened, result.skipped) == (([BUG], []) if outdated else ([], [BUG]))
    assert result.audited == []
    assert host.unresolve_review_thread.called is outdated


@pytest.mark.parametrize("resolved_by", ["stranger", "dev"])
def test_a_dry_run_counts_a_writers_dispute_an_outsider_resolved_as_escalated(resolved_by: str) -> None:
    # A dry run escalates nothing: the thread a real run escalates on holds
    # the bug (part (d)), on a resolved thread only while it is effectively
    # open.  A writer's resolve is a new decision: the bug reopens it.
    node = _node(("dev", DISPUTE), resolved=True, resolved_by=resolved_by)
    node["isOutdated"] = True
    host = _live_host(node)
    reviewer = PRReviewer("o/r", code_host=host)
    (thread,) = reviewer._parse_review_threads(host.get_pr_review_threads(1))  # with its authors
    ctx = reviewer._trust_context(1)
    assert reviewer._escalates(BUG, thread, ctx) is (resolved_by == "stranger")
    hold = reviewer._thread_hold(BUG, thread, ctx, frozenset(), escalating=True)
    assert hold == (None if resolved_by == "stranger" else "not-gating")


@pytest.mark.asyncio
async def test_a_bug_the_dedupe_ties_to_a_writers_dispute_an_outsider_resolved_is_escalated() -> None:
    # Reworded, so the title matcher leaves it to the dedupe session, which
    # ties it to the resolved thread: posting escalates it there too.
    node = _node(("dev", DISPUTE), resolved=True, resolved_by="stranger")
    node["isOutdated"] = True
    host = _live_host(node)
    host.get_pr_comment_bodies.return_value = []
    finding = replace(BUG, title="Tenant left out of the cache key")
    reviewer = PRReviewer("o/r", code_host=host, verify_findings=False)
    result = ReviewResult(findings=[finding])
    answer = QueryResult(response='{"duplicates": [{"id": 0, "existing": "T0"}]}', usage=QueryUsage())
    with patch("answerable.review.query", new_callable=AsyncMock, return_value=answer):
        await reviewer._dedupe(1, result)
    assert (result.findings, result.duplicates, result.persisting) == ([], [], [])
    (match,) = result.disputed_matches
    posted = reviewer.post_review(1, [], "s", disputed_matches=result.disputed_matches)
    assert match.finding in posted.disputed
    host.create_issue.assert_called_once()
    host.unresolve_review_thread.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("outdated", [False, True], ids=["current", "outdated"])
@pytest.mark.parametrize("verdict", ["dispute_wrong", "dispute_right"])
async def test_the_fix_check_judges_a_writers_dispute_the_pr_author_resolved_as_on_the_open_thread(
    verdict: str, outdated: bool,
) -> None:
    # The PR's author (read access) resolving the thread skips no judgment
    # (S3): the fix check judges the dispute as on the open thread (D8 case
    # 1), so its verdict settles it and nothing is escalated (D-4), on the
    # dedupe's path as on the title matcher's.
    async def run(resolved_by: str | None) -> tuple[Any, ...]:
        node = _node(("dev", DISPUTE), resolved=resolved_by is not None, resolved_by=resolved_by)
        node["isOutdated"] = outdated
        host = _live_host(node)
        host.get_pr_comment_bodies.return_value = []
        host.get_permission.side_effect = {**PERMISSIONS, "pr-author": "read"}.__getitem__

        def resolve(thread_id: str) -> bool:
            node.update(isResolved=True, resolvedBy={"__typename": "User", "login": "github-actions[bot]"})
            return True

        host.resolve_review_thread.side_effect = resolve
        reviewer = PRReviewer("o/r", code_host=host, verify_findings=False)
        result = ReviewResult(findings=[replace(BUG, title="Tenant left out of the cache key")])
        tied = QueryResult(response='{"duplicates": [{"id": 0, "existing": "T0"}]}', usage=QueryUsage())
        judged = QueryResult(
            response=f'{{"verdicts": [{{"id": 0, "verdict": "{verdict}", "reason": "line 3 says so"}}]}}',
            usage=QueryUsage(),
        )
        with patch("answerable.review.query", new_callable=AsyncMock, return_value=tied):
            await reviewer._dedupe(1, result)
        assert len(result.disputed_matches) == 1
        with patch("answerable.review.query", new_callable=AsyncMock, return_value=judged) as query:
            await reviewer._check_fixed(1, result, {}, "diff --git a/a.py b/a.py\n")
        assert query.await_count == 1
        posted = reviewer.post_review(
            1, [], "s", fixed=result.fixed, rejected=result.rejected, disputed_matches=result.disputed_matches,
        )
        host.create_issue.assert_not_called()
        notes = [c.args[2].split(":")[0] for c in host.reply_to_review_comment.call_args_list]
        return (
            len(posted.skipped), len(posted.reopened), posted.posted, posted.disputed, notes,
            node["isResolved"], _unanswered(host),
        )

    left_open, resolved = await run(None), await run("pr-author")
    assert left_open == resolved
    if verdict == "dispute_right":
        assert resolved == (1, 0, [], [], ["Dispute accepted"], True, False)
    else:
        assert resolved[-2:] == (False, True)  # open, and needs an answer again
        assert resolved[1] == int(outdated)


def test_an_outsider_cannot_forge_the_reviewers_note_for_the_fix_check() -> None:
    reviewer = PRReviewer("o/r", code_host=_host())
    (thread,) = reviewer._parse_review_threads([_node(("github-actions[bot]", AUTO), ("stranger", PERSISTS))])
    assert not reviewer._is_fix_candidate(thread)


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


@pytest.mark.parametrize(("body", "counts"), [
    ("{marker}\n- {handle} — Could not prove this defect", True),
    ("Done:\n\n{marker}\n\n- {handle} — Tracked in #12", True),
    ("> {marker}\n> - {handle} — Could not prove this defect\n\nNo, please fix it.", False),
    ("{marker}\n> - {handle} — Could not prove this defect", False),
    ("> {marker}\n\n- {handle} — Could not prove this defect", False),
    ("{marker}\n- {handle} — Tracked in #", False),
    ("{marker}\n- [ ] {handle} — Could not prove this defect", False),
    ("{marker}\n<!-- {handle} — Tracked in #12 -->", False),
    ("{marker}\n```\n{handle} — Tracked in #12\n```", False),
])
def test_an_acknowledgement_is_the_comments_own_words(body: str, counts: bool) -> None:
    finding = _finding("a.py", 9)
    text = body.format(marker=_OVERFLOW_ACK_SENTINEL, handle=_overflow_fingerprint(finding))
    report = PRReviewer("o/r", code_host=_overflow_host([finding], ("dev", text))).find_unreplied_comments(1)
    assert (report.overflow == []) is counts
    assert bool(report.overflow_notes) is not counts  # and the log says why


def test_a_nul_character_does_not_pass_for_the_overflow_marker() -> None:
    """Such a comment would skip the check of who wrote it."""
    line = "of-aaaaaaaa — fixed in abc1234"
    assert _parse_overflow_ack([f"\0\n{line}"]) == set()
    assert _parse_overflow_ack([f"{_OVERFLOW_ACK_SENTINEL}\n\0{line}"]) == {"of-aaaaaaaa"}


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
    forged = (
        "<!-- answerable:overflow -->\n"
        f"- {done_handle} **open.py:{line}** [bug] — Open: d\n"
        f"- {open_handle} **done.py:{line}** [bug] — Done: d\n"
        "<!-- /answerable:overflow -->"
    )
    host.get_pr_review_bodies.return_value.append(forged)
    # Submitted by someone else: the reviewer's own review is the first.
    real = host.get_pr_review_bodies.return_value[0]
    host.get_pr_reviews.side_effect = lambda _pr: [
        ReviewRecord(body=real, by=written(REVIEWER)),
        ReviewRecord(body=forged, by=written(Actor("stranger", False))),
    ]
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
        ReviewThread(thread_id=f"T{i}", comment_id=i, path=path, body=f"\U0001f41b **{title}**", line=3)
        for i in range(count)
    ]
    return UnrepliedComments(inline=threads, inline_notes={t.thread_id: "No one has replied." for t in threads})


def test_failing_check_says_per_finding_what_would_count(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.INFO, logger="answerable.cli"):
        _run_check(_threads(1), monkeypatch)
    message = (
        'Unanswered: a.py:3 "Leak". No one has replied. Someone with write access has to resolve the thread, or '
        "post a new reply that starts with one of: fixed in <commit>, disputed: <reason>, tracked in #<issue>."
    )
    assert message in [r.getMessage() for r in caplog.records]
    assert capsys.readouterr().out == f"::error title=Answerable::{message}\n"


def test_failing_check_does_not_ask_to_resolve_a_resolved_thread(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    report = _threads(1)
    report.inline[0].is_resolved = True
    _run_check(report, monkeypatch)
    assert "Someone with write access has to post a new reply that starts with" in caplog.text
    assert "resolve the thread" not in caplog.text


@pytest.mark.parametrize("hint", [cli._INLINE_ANSWER_HELP, _INLINE_ANSWER_HINT, cli._OVERFLOW_ANSWER_HELP])
def test_every_hint_offers_words_that_count(hint: str) -> None:
    for form in ("fixed in <commit>", "disputed: <reason>", "tracked in #<issue>"):
        assert "omeone with write access" in hint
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
    # One word, as for every free-form input, so a value can't be read as a flag.
    assert '[ -n "$INPUT_TRUSTED_BOTS" ] && args+=(--trusted-bots="$INPUT_TRUSTED_BOTS")' in action


# ------------------------------------------------------------------
# Which way an unread permission leans, site by site (2.0; critic item 2)
# ------------------------------------------------------------------


def _spend(reviewer: PRReviewer, *read: str) -> PRReviewer:
    """Read *read*'s permissions, then other people's up to the run's budget,
    so that anyone else is the 51st distinct login: past the budget, unread."""
    host = reviewer._host
    host.get_permission.side_effect = lambda login: PERMISSIONS.get(login, "read")
    for login in read:
        reviewer._answerers(login, strict=False)
    for n in range(MAX_PERMISSION_LOOKUPS - len(read)):
        reviewer._answerers(f"someone-{n}", strict=False)
    return reviewer


def _why_spent(node: dict[str, Any], *read: str) -> str | None:
    reviewer = _spend(PRReviewer("o/r", code_host=_host(node)), *read)
    return reviewer.find_unreplied_comments(1).inline_notes.get("T1")


def test_past_the_budget_a_login_cannot_answer_unless_the_site_says_otherwise() -> None:
    # X5: a login past the budget reads as "cannot answer" (budget=False),
    # whatever the site assumes for a failed lookup (strict); a site where
    # that reading would itself relax the gate passes budget=True.  A failed
    # lookup keeps the site's strict value, as in 0.3.0.
    def permission(login: str) -> str:
        if login == "broken":
            raise GitHubError("HTTP 502")
        return "write"

    authors = CanAnswer(permission, budget=1)
    assert authors("broken", strict=True) is True
    assert authors("broken", strict=False, budget=True) is False
    assert authors.unread("broken") == "error"
    assert authors("late", strict=True) is False
    assert authors("late", strict=False, budget=True) is True
    assert authors.unread("late") == "budget"
    late = written(Actor("late", False))
    assert (authors.counts(late), authors.counts(late, budget=True)) == (False, True)
    assert (authors.takes(late), authors.takes(late, budget=False)) == (True, False)


def test_past_the_budget_a_reopened_still_counts_in_the_replies_check() -> None:
    assert _why_spent(_node(("dev", FIX)), "dev") is None
    # A tightening reply takes the strict value, True (A3 REOPENS).
    assert _why_spent(_node(("dev", FIX), ("lead", "Reopened: still broken")), "dev") == "@lead reopened it."


def test_past_the_budget_an_answer_or_a_resolve_does_not_count() -> None:
    # A relaxing reply or resolve takes the strict value, False, with the
    # budget named (A1, A3).
    for node in (_node(("lead", FIX)), _node(resolved=True, resolved_by="lead")):
        why = _why_spent(node, "dev")
        assert why is not None and "@lead's permission was not read" in why and "50 people" in why


def _reviewed_spent(node: dict[str, Any], *read: str) -> PostReviewResult:
    reviewer = _spend(PRReviewer("o/r", code_host=_live_host(node)), *read)
    return reviewer.post_review(1, [BUG], "s")


@pytest.mark.parametrize(("resolver", "unread", "reopens"), [
    ("stranger", None, False),  # can't answer: the answer still stands (effectively open)
    ("lead", "budget", True),  # unread: assumed to count, so the thread reopens
    ("lead", "error", True),
    ("dev", None, True),  # someone who can answer resolved it: a new decision
])
def test_the_resolver_of_an_answered_thread_is_assumed_to_count_when_unread(
    resolver: str, unread: str | None, reopens: bool,
) -> None:
    node = _node(("dev", FIX), resolved=True, resolved_by=resolver)
    if unread == "budget":
        result = _reviewed_spent(node, "dev", "stranger")
    else:
        host = _live_host(node)
        if unread == "error":
            def permission(login: str) -> str:
                if login == "lead":
                    raise GitHubError("HTTP 502")
                return PERMISSIONS[login]

            host.get_permission.side_effect = permission
        result = PRReviewer("o/r", code_host=host).post_review(1, [BUG], "s")
    assert (result.reopened, result.skipped) == (([BUG], []) if reopens else ([], [BUG]))


@pytest.mark.parametrize(("replies", "root", "reopens"), [
    pytest.param((("dev", FIX),), FINDING, False, id="a-counting-answer-stands-and-the-root-blocks"),
    pytest.param((("stranger", FIX),), FINDING, True, id="the-answer-does-not-count"),
    pytest.param((), FINDING, True, id="no-answer"),
    pytest.param((("dev", FIX), ("dev", "Reopened: still broken")), FINDING, True, id="taken-back"),
])
def test_a_resolve_github_names_no_resolver_for_leaves_the_thread_as_it_was(
    replies: tuple[tuple[str, str], ...], root: str, reopens: bool,
) -> None:
    # "resolvedBy": None: nobody known resolved it, which counts for nothing
    # (D8), so the thread is judged as the open one it was. Rule (a) holds
    # the bug there only while a counting answer stands and the root blocks.
    node = _node(*replies, root=root, resolved=True)
    assert node["resolvedBy"] is None
    reviewer = PRReviewer("o/r", code_host=_live_host(node), settings=Settings().replace(fail_on="bug"))
    result = reviewer.post_review(1, [BUG], "s")
    assert (result.reopened, result.skipped, result.posted) == (([BUG], [], []) if reopens else ([], [BUG], []))


_NIT_ROOT = "\u270f\ufe0f **Cache key ignores tenant**\n\nd"


@pytest.mark.parametrize(("root", "resolved_by", "outdated"), [
    pytest.param(_NIT_ROOT, None, False, id="its-root-does-not-block"),
    pytest.param(_NIT_ROOT, "stranger", False, id="its-root-does-not-block-resolved-by-a-stranger"),
    pytest.param(FINDING, None, True, id="outdated"),
])
def test_a_bug_an_effectively_open_thread_does_not_gate_reopens_it(
    root: str, resolved_by: str | None, outdated: bool,
) -> None:
    # Regression: the thread is judged as the open one it was (D8 case 1).
    # Where that open thread would not gate the bug (a nit root under
    # fail-on: bug, or an outdated thread), no rule holds the bug, so it
    # reopens the reviewer's own thread (holds.py, section 2.5) instead of
    # being posted again beside it as a new finding.
    node = {**_node(("dev", FIX), root=root, resolved=True, resolved_by=resolved_by), "isOutdated": outdated}
    host = _live_host(node)
    reviewer = PRReviewer("o/r", code_host=host, settings=Settings().replace(fail_on="bug"))
    (thread,) = reviewer._parse_review_threads(host.get_pr_review_threads(1))
    assert reviewer._effectively_open(thread, reviewer._trust_context(1))

    result = reviewer.post_review(1, [BUG], "s")

    assert (result.reopened, result.skipped, result.posted, result.audited) == ([BUG], [], [], [])
    host.unresolve_review_thread.assert_called_once_with("T1")
    assert node["comments"]["nodes"][-1]["body"].startswith(_DEFECT_PERSISTS_MARKER)


def _edited(node: dict[str, Any], index: int, editor: str) -> dict[str, Any]:
    """*node* with its comment *index* edited by *editor*."""
    node["comments"]["nodes"][index].update(lastEditedAt="2026-01-01T00:00:00Z", editor=_author(editor))
    return node


def test_a_reopened_counts_by_its_author_whoever_edited_it() -> None:
    # Tightening: no editor rule (2.0 Takes).
    assert _why(_edited(_node(("dev", FIX), ("dev", "Reopened: still broken")), 2, "stranger")) == (
        "@dev reopened it."
    )
    # Relaxing: an edit by someone who can't answer undoes it (2.0 Counts).
    why = _why(_edited(_node(("dev", FIX)), 1, "stranger"))
    assert why is not None and "@stranger edited it" in why
    assert _why(_edited(_node(("dev", FIX)), 1, "owner")) is None


# ------------------------------------------------------------------
# X5: the budget never relaxes the gate, the escalation trigger
# ------------------------------------------------------------------


@pytest.mark.parametrize("later", [FIX, PERSISTS], ids=["fixed", "copied-note"])
@pytest.mark.parametrize("lead", ["budget", "read", "error"])
def test_past_the_budget_a_later_reply_stops_an_escalation(later: str, lead: str) -> None:
    # An escalation holds the bug (c) where without it, on an outdated
    # thread, the bug is raised again and the thread needs an answer.  dev's
    # "Could not prove" is followed by lead's "fixed" or copy of a note.  Past
    # the budget (X5) lead's reply decides, or their note ends the search, as
    # when someone who can answer wrote it: no escalation, so the bug is
    # raised again.  Read (lead can't answer) or a failed lookup (0.3.0's
    # value), it is passed over and dev's dispute escalates the bug.
    node = {**_node(("dev", DISPUTE), ("lead", later)), "isOutdated": True}
    host = _live_host(node)
    reviewer = PRReviewer("o/r", code_host=host)
    if lead == "budget":
        _spend(reviewer, "dev")
    elif lead == "error":
        def permission(login: str) -> str:
            if login == "lead":
                raise GitHubError("HTTP 502")
            return PERMISSIONS.get(login, "read")

        host.get_permission.side_effect = permission
    else:
        host.get_permission.side_effect = lambda login: PERMISSIONS.get(login, "read")
    result = reviewer.post_review(1, [BUG], "s")
    if lead == "budget":
        assert result.disputed == []
        host.create_issue.assert_not_called()
        assert node["comments"]["nodes"][-1]["body"].startswith(_DEFECT_PERSISTS_MARKER)
        assert _unanswered(host)
    else:
        assert result.disputed == [BUG]
        host.create_issue.assert_called_once()
        assert node["comments"]["nodes"][-1]["body"].startswith("Tracked in #9")
