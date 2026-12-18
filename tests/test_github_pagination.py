"""GitHubClient's author-aware reads: every page, or a GitHubError (gh mocked)."""

from __future__ import annotations

import itertools
import json
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from answerable.github import (
    MAX_ISSUE_PAGES,
    MAX_PAGES,
    CommentRecord,
    GitHubClient,
    GitHubError,
)
from answerable.identity import Actor

BOT = {"__typename": "Bot", "login": "github-actions"}
USER = {"__typename": "User", "login": "Maintainer"}
SHA = "0123456789abcdef0123456789abcdef01234567"


def _out(payload: object) -> MagicMock:
    result = MagicMock()
    result.stdout = json.dumps(payload)
    return result


def _page(nodes: list[Any], *, more: bool = False, cursor: str | None = "c") -> dict[str, Any]:
    return {"nodes": nodes, "pageInfo": {"hasNextPage": more, "endCursor": cursor if more else None}}


def _pr(key: str, conn: dict[str, Any]) -> MagicMock:
    return _out({"data": {"repository": {"pullRequest": {key: conn}}}})


def _arg(cmd: list[str], name: str) -> str | None:
    for flag, value in itertools.pairwise(cmd):
        if flag in ("-f", "-F") and value.startswith(f"{name}="):
            return value.split("=", 1)[1]
    return None


class TestPagination:
    def test_reviews_follow_every_page(self) -> None:
        client = GitHubClient(repo="o/r")
        review = {"databaseId": 1, "body": "b", "state": "COMMENTED", "author": BOT, "lastEditedAt": None,
                  "commit": {"oid": SHA}, "comments": {"totalCount": 3}}
        pages = [_pr("reviews", _page([review], more=True, cursor="p2")), _pr("reviews", _page([review]))]
        with patch.object(client, "_run", side_effect=pages) as run:
            records = client.get_pr_reviews(9)
        assert len(records) == 2
        assert records[0].by.written_by(Actor("github-actions[bot]", True))
        assert (records[0].commit, records[0].comment_count, records[0].database_id) == (SHA, 3, 1)
        assert _arg(run.call_args_list[0][0][0], "after") is None
        assert _arg(run.call_args_list[1][0][0], "after") == "p2"
        assert _arg(run.call_args_list[1][0][0], "pr") == "9"

    def test_reviews_record_when_they_were_submitted(self) -> None:
        client = GitHubClient(repo="o/r")
        nodes = [
            {"databaseId": 1, "body": "b", "author": BOT, "lastEditedAt": None,
             "submittedAt": "2026-05-01T12:00:00Z"},
            {"databaseId": 2, "body": "b", "author": BOT, "lastEditedAt": None, "submittedAt": None},
            {"databaseId": 3, "body": "b", "author": BOT, "lastEditedAt": None, "submittedAt": 7},
        ]
        with patch.object(client, "_run", return_value=_pr("reviews", _page(nodes))) as run:
            records = client.get_pr_reviews(9)
        assert [r.submitted_at for r in records] == ["2026-05-01T12:00:00Z", "", ""]
        query = _arg(run.call_args_list[0][0][0], "query") or ""
        assert "submittedAt" in query

    def test_thread_comments_say_when_they_were_written(self) -> None:
        client = GitHubClient(repo="o/r")
        thread = {"id": "T", "isResolved": False, "isOutdated": False, "resolvedBy": None,
                  "comments": _page([{"databaseId": 5, "body": "x", "createdAt": "2026-05-01T12:00:00Z"}])}
        reply = _out({"data": {"repository": {"pullRequest": {"reviewThreads": _page([thread])}}}})
        with patch.object(client, "_run", return_value=reply) as run:
            client.get_pr_review_threads(9)
        query = _arg(run.call_args_list[0][0][0], "query") or ""
        assert "createdAt" in query

    def test_more_than_the_cap_fails_closed(self) -> None:
        client = GitHubClient(repo="o/r")
        endless = _pr("comments", _page([], more=True, cursor="next"))
        with patch.object(client, "_run", return_value=endless) as run, pytest.raises(GitHubError, match="pages"):
            client.get_pr_issue_comments(1)
        assert run.call_count == MAX_PAGES

    @pytest.mark.parametrize("conn", [
        {"nodes": []},                                             # no pageInfo
        {"pageInfo": {"hasNextPage": False}},                      # no nodes
        {"nodes": [], "pageInfo": {"hasNextPage": True}},          # no cursor
        {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": ""}},
        None,
    ])
    def test_a_malformed_page_fails_closed(self, conn: object) -> None:
        client = GitHubClient(repo="o/r")
        with patch.object(client, "_run", return_value=_pr("comments", conn)), pytest.raises(GitHubError):
            client.get_pr_issue_comments(1)

    def test_graphql_errors_beside_data_fail(self) -> None:
        client = GitHubClient(repo="o/r")
        reply = _out({"data": {"repository": {"pullRequest": {"comments": _page([])}}}, "errors": [{"m": 1}]})
        with patch.object(client, "_run", return_value=reply), pytest.raises(GitHubError):
            client.get_pr_issue_comments(1)

    def test_no_repo_fails_closed(self) -> None:
        with pytest.raises(GitHubError):
            GitHubClient(repo=None).get_pr_reviews(1)
        with pytest.raises(GitHubError):
            GitHubClient(repo="o/r/x").get_pr_issue_comments(1)

    def test_comments_record_authors_and_edits(self) -> None:
        client = GitHubClient(repo="o/r")
        nodes = [
            {"databaseId": 5, "body": "hi", "author": USER, "lastEditedAt": None},
            {"databaseId": 6, "body": None, "author": BOT, "lastEditedAt": "t", "editor": USER},
            "junk",
        ]
        with patch.object(client, "_run", return_value=_pr("comments", _page(nodes))):
            records = client.get_pr_issue_comments(1)
        assert [r.database_id for r in records] == [5, 6]
        assert isinstance(records[0], CommentRecord)
        assert records[0].by.author == Actor("maintainer", False)
        assert records[1].body == ""
        assert records[1].by.edited_by_other()


def _threads(conn: dict[str, Any]) -> MagicMock:
    return _pr("reviewThreads", conn)


def _thread(tid: str, comments: dict[str, Any]) -> dict[str, Any]:
    return {"id": tid, "isResolved": False, "isOutdated": False, "comments": comments}


class TestReviewThreads:
    def test_each_threads_comments_are_read_to_the_end(self) -> None:
        client = GitHubClient(repo="o/r")
        first = _threads(_page([_thread("T1", _page([{"body": "root"}], more=True, cursor="k1"))]))
        more1 = _out({"data": {"node": {"comments": _page([{"body": "r1"}], more=True, cursor="k2")}}})
        more2 = _out({"data": {"node": {"comments": _page([{"body": "r2"}])}}})
        with patch.object(client, "_run", side_effect=[first, more1, more2]) as run:
            threads = client.get_pr_review_threads(1)
        bodies = [c["body"] for c in threads[0]["comments"]["nodes"]]
        assert bodies == ["root", "r1", "r2"]
        assert _arg(run.call_args_list[1][0][0], "id") == "T1"
        assert _arg(run.call_args_list[2][0][0], "after") == "k2"

    def test_endless_replies_fail_closed(self) -> None:
        client = GitHubClient(repo="o/r")
        first = _threads(_page([_thread("T1", _page([], more=True, cursor="k"))]))
        more = _out({"data": {"node": {"comments": _page([], more=True, cursor="k")}}})
        with patch.object(client, "_run", side_effect=[first] + [more] * (MAX_PAGES + 1)), \
                pytest.raises(GitHubError, match="replies"):
            client.get_pr_review_threads(1)

    @pytest.mark.parametrize("comments", [
        None,
        {"nodes": []},
        {"pageInfo": {"hasNextPage": False}},
    ])
    def test_a_thread_without_its_comments_fails(self, comments: object) -> None:
        client = GitHubClient(repo="o/r")
        reply = _threads(_page([{"id": "T1", "comments": comments}]))
        with patch.object(client, "_run", return_value=reply), pytest.raises(GitHubError):
            client.get_pr_review_threads(1)

    def test_a_missing_reply_page_fails(self) -> None:
        client = GitHubClient(repo="o/r")
        first = _threads(_page([_thread("T1", _page([], more=True, cursor="k"))]))
        empty = _out({"data": {"node": None}})
        with patch.object(client, "_run", side_effect=[first, empty]), pytest.raises(GitHubError):
            client.get_pr_review_threads(1)

    def test_more_than_the_cap_of_threads_fails(self) -> None:
        client = GitHubClient(repo="o/r")
        endless = _threads(_page([], more=True, cursor="n"))
        with patch.object(client, "_run", return_value=endless), pytest.raises(GitHubError):
            client.get_pr_review_threads(1)


class TestViewer:
    def test_read_once_and_normalized(self) -> None:
        client = GitHubClient(repo="o/r")
        reply = _out({"data": {"viewer": {"__typename": "Bot", "login": "github-actions[bot]"}}})
        with patch.object(client, "_run", return_value=reply) as run:
            assert client.get_viewer() == Actor("github-actions[bot]", True)
            assert client.get_viewer() == Actor("github-actions[bot]", True)
        assert run.call_count == 1

    def test_a_bots_viewer_typed_user_is_the_bot(self) -> None:
        """``viewer`` is typed ``User``: a bot's token gives ``name[bot]`` typed ``User``."""
        client = GitHubClient(repo="o/r")
        reply = _out({"data": {"viewer": {"__typename": "User", "login": "github-actions[bot]"}}})
        with patch.object(client, "_run", return_value=reply):
            assert client.get_viewer() == Actor("github-actions[bot]", True)

    @pytest.mark.parametrize("viewer", [
        None, {"login": "x"}, {"__typename": "User", "login": "app/x"}, {"__typename": "Robot", "login": "x"},
    ])
    def test_unknown_viewer_raises(self, viewer: object) -> None:
        client = GitHubClient(repo="o/r")
        with patch.object(client, "_run", return_value=_out({"data": {"viewer": viewer}})), \
                pytest.raises(GitHubError):
            client.get_viewer()


class TestPushPermission:
    def test_push_flag_and_cache(self) -> None:
        client = GitHubClient(repo="o/r")
        reply = _out({"user": {"permissions": {"push": True}}})
        with patch.object(client, "_run", return_value=reply) as run:
            assert client.get_push_permission("Maintainer") is True
            assert client.get_push_permission("maintainer") is True
        assert run.call_count == 1
        assert run.call_args[0][0] == ["gh", "api", "repos/o/r/collaborators/maintainer/permission"]

    @pytest.mark.parametrize("payload", [
        {"user": {"permissions": {"push": False}}},
        {"user": {"permissions": {"push": "true"}}},
        {"permission": "write"},
        [],
    ])
    def test_anything_but_push_true_is_false(self, payload: object) -> None:
        client = GitHubClient(repo="o/r")
        with patch.object(client, "_run", return_value=_out(payload)):
            assert client.get_push_permission("someone") is False

    def test_not_found_is_false(self) -> None:
        client = GitHubClient(repo="o/r")
        with patch.object(client, "_run", side_effect=GitHubError("nf", status=404)):
            assert client.get_push_permission("someone") is False

    def test_other_failures_raise(self) -> None:
        client = GitHubClient(repo="o/r")
        with patch.object(client, "_run", side_effect=GitHubError("boom", status=502)), \
                pytest.raises(GitHubError):
            client.get_push_permission("someone")

    @pytest.mark.parametrize("login", ["mona-cat_octo", "octo_admin", "Mona-Cat_Octo"])
    def test_a_managed_user_login_is_looked_up(self, login: str) -> None:
        # Enterprise Managed Users are IDP-USERNAME_SHORTCODE: always an underscore.
        client = GitHubClient(repo="o/r")
        reply = _out({"user": {"permissions": {"push": True}}})
        with patch.object(client, "_run", return_value=reply) as run:
            assert client.get_push_permission(login) is True
        assert run.call_args[0][0] == [
            "gh", "api", f"repos/o/r/collaborators/{login.lower()}/permission",
        ]

    @pytest.mark.parametrize("login", [
        "dependabot[bot]", "../admin", "a b", "", "-x", "_x", "x_", "a/b",
    ])
    def test_a_login_that_is_not_a_persons_is_false_without_a_call(self, login: str) -> None:
        client = GitHubClient(repo="o/r")
        with patch.object(client, "_run") as run:
            assert client.get_push_permission(login) is False
        run.assert_not_called()


def _issues(nodes: list[Any], **kw: Any) -> MagicMock:
    return _out({"data": {"repository": {"issues": _page(nodes, **kw)}}})


class TestOpenIssues:
    def test_authors_labels_and_title_setter(self) -> None:
        client = GitHubClient(repo="o/r")
        nodes = [
            {"number": 1, "title": "t", "body": "b", "author": USER, "lastEditedAt": None,
             "labels": {"nodes": [{"name": "ai-review"}, {"x": 1}]},
             "timelineItems": {"nodes": []}},
            {"number": 2, "title": "t2", "body": None, "author": USER, "lastEditedAt": None,
             "labels": None, "timelineItems": {"nodes": [{"actor": BOT}]}},
            {"number": 3, "title": "t3", "author": USER, "lastEditedAt": None},
            {"number": "4"},
        ]
        with patch.object(client, "_run", return_value=_issues(nodes)):
            records = client.list_open_issues()
        assert [r.number for r in records] == [1, 2, 3]
        assert records[0].labels == ("ai-review",)
        assert records[0].title_by == Actor("maintainer", False)
        assert records[1].title_by == Actor("github-actions[bot]", True)
        assert records[2].title_by is None  # renames not read: unknown

    def test_stops_after_the_page_cap_without_failing(self) -> None:
        client = GitHubClient(repo="o/r")
        node = {"number": 1, "title": "t", "author": USER, "lastEditedAt": None, "timelineItems": {"nodes": []}}
        with patch.object(client, "_run", return_value=_issues([node], more=True, cursor="n")) as run:
            records = client.list_open_issues()
        assert run.call_count == MAX_ISSUE_PAGES
        assert len(records) == MAX_ISSUE_PAGES

    def test_a_failed_read_raises(self) -> None:
        client = GitHubClient(repo="o/r")
        with patch.object(client, "_run", side_effect=GitHubError("down")), pytest.raises(GitHubError):
            client.list_open_issues()

    def test_the_label_filter_is_sent_with_the_query(self) -> None:
        # D5: issues are listed by label server-side, so a large repository
        # costs a page of its ai-review issues, not of all of them.
        client = GitHubClient(repo="o/r")
        with patch.object(client, "_run", return_value=_issues([])) as run:
            client.list_open_issues(labels=("ai-review",))
            client.list_open_issues()
        labelled, everything = (_arg(call.args[0], "query") or "" for call in run.call_args_list)
        assert 'issues(states:OPEN,labels:["ai-review"],' in labelled
        assert "labels:[" not in everything

    @pytest.mark.parametrize("label", ['x"]){evil}', "", "-flag", "a" * 51])
    def test_a_label_that_is_not_plain_text_is_refused(self, label: str) -> None:
        client = GitHubClient(repo="o/r")
        with patch.object(client, "_run") as run, pytest.raises(ValueError):
            client.list_open_issues(labels=(label,))
        run.assert_not_called()
