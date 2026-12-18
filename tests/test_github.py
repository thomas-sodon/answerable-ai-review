"""Tests for answerable.github — GitHubClient with subprocess mocked."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from hosts import REVIEWER, pr_meta

from answerable.fences import Fence
from answerable.github import DiffTooLargeError, GitHubClient, GitHubError
from answerable.markers import _DEFECT_PERSISTS_MARKER, diff_hash
from answerable.review import PRReviewer


class TestListIssuesUsesRun:
    """Verify list_issues delegates to _run instead of calling subprocess directly."""

    def test_list_issues_delegates_to_run(self) -> None:
        """list_issues must call self._run, not subprocess.run directly."""
        client = GitHubClient(repo="owner/repo")
        issues_json = json.dumps([{"number": 1, "title": "Bug"}])
        mock_result = MagicMock()
        mock_result.stdout = issues_json

        with patch.object(client, "_run", return_value=mock_result) as mock_run:
            result = client.list_issues(state="open")

        mock_run.assert_called_once()
        cmd = mock_run.call_args[0][0]
        assert "gh" in cmd
        assert "issue" in cmd
        assert "list" in cmd
        assert result == [{"number": 1, "title": "Bug"}]

    def test_list_issues_catches_github_error(self) -> None:
        """list_issues returns None when _run raises GitHubError."""
        client = GitHubClient(repo="owner/repo")

        with patch.object(client, "_run", side_effect=GitHubError("timeout")):
            result = client.list_issues()

        assert result is None

    def test_list_issues_no_repo_returns_none(self) -> None:
        """list_issues returns None when no repo is configured."""
        client = GitHubClient(repo=None)
        result = client.list_issues()
        assert result is None

    def test_list_issues_invalid_json_returns_none(self) -> None:
        """list_issues returns None when _run returns invalid JSON."""
        client = GitHubClient(repo="owner/repo")
        mock_result = MagicMock()
        mock_result.stdout = "not-json"

        with patch.object(client, "_run", return_value=mock_result):
            result = client.list_issues()

        assert result is None

    def test_list_issues_passes_labels(self) -> None:
        """list_issues includes --label flags for each label."""
        client = GitHubClient(repo="owner/repo")
        mock_result = MagicMock()
        mock_result.stdout = "[]"

        with patch.object(client, "_run", return_value=mock_result) as mock_run:
            client.list_issues(labels=["bug", "critical"])

        cmd = mock_run.call_args[0][0]
        assert "--label" in cmd
        label_indices = [i for i, arg in enumerate(cmd) if arg == "--label"]
        assert len(label_indices) == 2
        assert cmd[label_indices[0] + 1] == "bug"
        assert cmd[label_indices[1] + 1] == "critical"

    def test_list_issues_does_not_call_subprocess_directly(self) -> None:
        """Ensure subprocess.run is NOT called directly by list_issues.

        This is the key regression test: list_issues must route through _run.
        """
        client = GitHubClient(repo="owner/repo")
        mock_result = MagicMock()
        mock_result.stdout = "[]"

        with (
            patch.object(client, "_run", return_value=mock_result),
            patch("answerable.github.subprocess.run") as mock_subprocess,
        ):
            client.list_issues()

        mock_subprocess.assert_not_called()


class TestGetPrDiff:
    """Tests for GitHubClient.get_pr_diff."""

    def test_get_pr_diff_success(self) -> None:
        """get_pr_diff returns the full branch diff via gh pr diff."""
        client = GitHubClient(repo="owner/repo")
        mock_result = MagicMock()
        mock_result.stdout = "diff --git a/file.py b/file.py\n+new line\n"

        with patch.object(client, "_run", return_value=mock_result) as mock_run:
            result = client.get_pr_diff(42)

        assert result == "diff --git a/file.py b/file.py\n+new line\n"
        mock_run.assert_called_once()
        cmd = mock_run.call_args[0][0]
        assert cmd == ["gh", "pr", "diff", "42", "--repo", "owner/repo"]

    def test_get_pr_diff_failure_raises(self) -> None:
        """A failed fetch must not look like a PR with no changes."""
        client = GitHubClient(repo="owner/repo")

        with (
            patch.object(client, "_run", side_effect=GitHubError("timeout")),
            pytest.raises(GitHubError, match="timeout"),
        ):
            client.get_pr_diff(42)

    def test_get_pr_diff_empty_diff_is_returned(self) -> None:
        """A PR that really changes nothing is not a failure."""
        client = GitHubClient(repo="owner/repo")

        with patch.object(client, "_run", return_value=MagicMock(stdout="")):
            assert client.get_pr_diff(42) == ""

    def test_get_pr_diff_keeps_every_byte_of_a_line(self) -> None:
        """A carriage return is part of a line to git, and the diff hash."""
        diff = (
            "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1,2 @@\n x\n"
            "+y = 2\rindex = 1\r\n+caf\u00e9\n"
        )
        real_run = subprocess.run

        def gh(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
            assert cmd[:3] == ["gh", "pr", "diff"]
            # Stands in for gh, writing the diff's bytes.
            script = "import sys; sys.stdout.buffer.write(bytes.fromhex(sys.argv[1]))"
            return real_run([sys.executable, "-c", script, diff.encode().hex()], **kwargs)

        with patch("answerable.github.subprocess.run", side_effect=gh):
            assert GitHubClient(repo="owner/repo").get_pr_diff(42) == diff

    def test_get_pr_diff_keeps_bytes_that_are_not_utf8(self) -> None:
        """A Latin-1 file in the diff neither ends the run nor blurs the diff hash."""
        head = b"diff --git a/m.properties b/m.properties\n@@ -1 +1 @@\n-name=cafe\n+name=caf"
        real_run = subprocess.run

        def read(raw: bytes) -> str:
            def gh(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
                script = "import sys; sys.stdout.buffer.write(bytes.fromhex(sys.argv[1]))"
                return real_run([sys.executable, "-c", script, raw.hex()], **kwargs)

            with patch("answerable.github.subprocess.run", side_effect=gh):
                return GitHubClient(repo="owner/repo").get_pr_diff(42)

        e_acute, e_grave = read(head + b"\xe9\n"), read(head + b"\xe8\n")
        assert e_acute.endswith("+name=caf\udce9\n")
        assert e_acute.encode("utf-8", "surrogateescape") == head + b"\xe9\n"
        assert diff_hash(e_acute) != diff_hash(e_grave)
        # The prompt shows the byte and holds only text that can be sent.
        shown = Fence("0" * 16).wrap("diff", e_acute, reveal=True)
        assert "+name=caf<U+DCE9>" in shown
        shown.encode("utf-8")

    def test_get_pr_diff_read_as_bytes_still_names_a_refused_diff(self) -> None:
        error = subprocess.CalledProcessError(
            1, ["gh", "pr", "diff", "42"], output=b"", stderr=b"HTTP 406: Sorry, the diff exceeded the maximum",
        )
        with (
            patch("answerable.github.subprocess.run", side_effect=error),
            pytest.raises(DiffTooLargeError) as caught,
        ):
            GitHubClient(repo="owner/repo").get_pr_diff(42)
        assert caught.value.status == 406 and "the diff exceeded" in str(caught.value)

    def test_get_pr_diff_no_repo_omits_flag(self) -> None:
        """get_pr_diff omits --repo when no repo is configured."""
        client = GitHubClient(repo=None)
        mock_result = MagicMock()
        mock_result.stdout = "some diff"

        with patch.object(client, "_run", return_value=mock_result) as mock_run:
            result = client.get_pr_diff(1)

        assert result == "some diff"
        cmd = mock_run.call_args[0][0]
        assert cmd == ["gh", "pr", "diff", "1"]
        assert "--repo" not in cmd


def _page(nodes: object, cursor: str | None = None) -> dict[str, object]:
    """A GraphQL connection: the last page, or one that *cursor* continues."""
    return {"nodes": nodes, "pageInfo": {"hasNextPage": cursor is not None, "endCursor": cursor}}


class TestGetPrReviewThreads:
    """Tests for GitHubClient.get_pr_review_threads."""

    def test_uses_cli_flags_not_stdin(self) -> None:
        """get_pr_review_threads must use -f/-F flags, not --input -."""
        client = GitHubClient(repo="owner/repo")
        mock_result = MagicMock()
        mock_result.stdout = json.dumps({
            "data": {"repository": {"pullRequest": {"reviewThreads": _page([])}}},
        })

        with patch.object(client, "_run", return_value=mock_result) as mock_run:
            client.get_pr_review_threads(42)

        mock_run.assert_called_once()
        cmd = mock_run.call_args[0][0]
        assert cmd[0:3] == ["gh", "api", "graphql"]
        assert "--input" not in cmd
        # Verify -f and -F flags are used
        f_indices = [i for i, v in enumerate(cmd) if v == "-f"]
        assert len(f_indices) == 3  # query, owner, repo
        big_f_indices = [i for i, v in enumerate(cmd) if v == "-F"]
        assert len(big_f_indices) == 1  # pr (integer)
        assert cmd[big_f_indices[0] + 1] == "pr=42"
        # input_data should not be passed
        assert "input_data" not in (mock_run.call_args[1] or {})

    def test_graphql_query_includes_is_outdated(self) -> None:
        """GraphQL query must request isOutdated so the reviewer can skip
        threads where the commented code has changed."""
        client = GitHubClient(repo="owner/repo")
        mock_result = MagicMock()
        mock_result.stdout = json.dumps({
            "data": {"repository": {"pullRequest": {"reviewThreads": _page([])}}},
        })

        with patch.object(client, "_run", return_value=mock_result) as mock_run:
            client.get_pr_review_threads(1)

        cmd = mock_run.call_args[0][0]
        # The query string is passed as "-f" "query=..."
        query_arg = next(
            cmd[i + 1] for i, v in enumerate(cmd)
            if v == "-f" and cmd[i + 1].startswith("query=")
        )
        assert "isOutdated" in query_arg

    def test_graphql_query_includes_comment_line_and_author(self) -> None:
        """The dedupe session labels existing threads with location and author."""
        client = GitHubClient(repo="owner/repo")
        mock_result = MagicMock()
        mock_result.stdout = json.dumps({
            "data": {"repository": {"pullRequest": {"reviewThreads": _page([])}}},
        })

        with patch.object(client, "_run", return_value=mock_result) as mock_run:
            client.get_pr_review_threads(1)

        cmd = mock_run.call_args[0][0]
        query_arg = next(
            cmd[i + 1] for i, v in enumerate(cmd)
            if v == "-f" and cmd[i + 1].startswith("query=")
        )
        for fragment in (
            "line", "originalLine", "author{__typename login}", "lastEditedAt",
            "editor{__typename login}", "pageInfo{hasNextPage endCursor}",
            "resolvedBy{__typename login}",
        ):
            assert fragment in query_arg

    def test_both_queries_ask_for_the_union_of_main_and_the_branch_fields(self) -> None:
        """0.3.0's fields and the branch's edit fields, on the first page of a
        thread's comments and on every later one (D12)."""
        client = GitHubClient(repo="owner/repo")
        more = {"id": "T1", "isResolved": False, "comments": _page([], "c1")}
        first = MagicMock(stdout=json.dumps({
            "data": {"repository": {"pullRequest": {"reviewThreads": _page([more])}}},
        }))
        rest = MagicMock(stdout=json.dumps({"data": {"node": {"comments": _page([])}}}))

        with patch.object(client, "_run", side_effect=[first, rest]) as mock_run:
            client.get_pr_review_threads(1)

        queries = [
            next(arg for arg in call.args[0] if arg.startswith("query=")) for call in mock_run.call_args_list
        ]
        assert len(queries) == 2
        thread_fields = re.search(r"nodes\{(id isResolved isOutdated resolvedBy\{__typename login\}) ", queries[0])
        assert thread_fields is not None
        comment_fields = (
            "databaseId path body line originalLine createdAt "
            "author{__typename login} lastEditedAt editor{__typename login}"
        )
        for query in queries:
            assert f"nodes{{{comment_fields}}}" in query

    def test_success_returns_nodes(self) -> None:
        """get_pr_review_threads returns thread nodes on success."""
        client = GitHubClient(repo="owner/repo")
        nodes = [{"id": "T1", "isResolved": False, "comments": _page([])}]
        mock_result = MagicMock()
        mock_result.stdout = json.dumps({
            "data": {"repository": {"pullRequest": {"reviewThreads": _page(nodes)}}},
        })

        with patch.object(client, "_run", return_value=mock_result):
            result = client.get_pr_review_threads(1)

        assert result == nodes

    @pytest.mark.parametrize("repo", [None, "repo", "org/repo/extra", "github.com/owner/repo", "/repo"])
    def test_repo_not_owner_slash_name_raises(self, repo: str | None) -> None:
        """An empty list would read as "every finding is answered"."""
        client = GitHubClient(repo=repo)
        with patch.object(client, "_run") as run, pytest.raises(GitHubError, match="owner/repo"):
            client.get_pr_review_threads(1)
        run.assert_not_called()

    def test_github_error_raises(self) -> None:
        """get_pr_review_threads raises when the gh CLI fails."""
        client = GitHubClient(repo="owner/repo")

        with (
            patch.object(client, "_run", side_effect=GitHubError("fail")),
            pytest.raises(GitHubError, match="fail"),
        ):
            client.get_pr_review_threads(1)

    @pytest.mark.parametrize("data", [
        None,
        {"repository": {"pullRequest": None}},
        {"repository": {"pullRequest": {"reviewThreads": {"nodes": None}}}},
    ])
    def test_graphql_errors_raise(self, data: object) -> None:
        """get_pr_review_threads raises when GraphQL returns no thread list."""
        client = GitHubClient(repo="owner/repo")
        mock_result = MagicMock()
        mock_result.stdout = json.dumps({
            "data": data,
            "errors": [{"message": "Something went wrong"}],
        })

        with (
            patch.object(client, "_run", return_value=mock_result),
            pytest.raises(GitHubError, match="Something went wrong"),
        ):
            client.get_pr_review_threads(1)

    def test_invalid_json_raises(self) -> None:
        """get_pr_review_threads raises on malformed JSON."""
        client = GitHubClient(repo="owner/repo")
        mock_result = MagicMock()
        mock_result.stdout = "not-json"

        with (
            patch.object(client, "_run", return_value=mock_result),
            pytest.raises(GitHubError),
        ):
            client.get_pr_review_threads(1)

    @staticmethod
    def _threads(*pages: object) -> tuple[list[dict[str, object]], MagicMock]:
        """Read PR 1's threads with *pages* as the successive GraphQL ``data``."""
        client = GitHubClient(repo="owner/repo")
        results = [MagicMock(stdout=json.dumps({"data": page})) for page in pages]
        with patch.object(client, "_run", side_effect=results) as run:
            return client.get_pr_review_threads(1), run

    @staticmethod
    def _thread_page(*args: object) -> dict[str, object]:
        return {"repository": {"pullRequest": {"reviewThreads": _page(*args)}}}

    def test_reads_every_page_of_threads(self) -> None:
        first, second = ({"id": i, "comments": _page([{"body": i}])} for i in ("T1", "T2"))
        threads, run = self._threads(
            self._thread_page([first], "CUR"), self._thread_page([second]),
        )

        assert [t["id"] for t in threads] == ["T1", "T2"]
        commands = [c.args[0] for c in run.call_args_list]
        assert not any(arg.startswith("after=") for arg in commands[0])
        assert commands[1][-2:] == ["-f", "after=CUR"]

    def test_reads_every_page_of_comments(self) -> None:
        """A reply past the first 100 decides whether the thread is answered."""
        root = {"databaseId": 5, "path": "a.py", "body": "\U0001f41b **Leak**\n\nd"}
        thread = {"id": "T1", "isResolved": False, "isOutdated": False,
                  "comments": _page([root, {"body": "fixed"}], "C1")}
        threads, run = self._threads(
            self._thread_page([thread]),
            {"node": {"comments": _page([{"body": "hm"}], "C2")}},
            {"node": {"comments": _page([{
                "body": f"{_DEFECT_PERSISTS_MARKER} in the current PR",
                "author": {"__typename": "Bot", "login": "github-actions"},
            }])}},
        )

        second, third = (c.args[0] for c in run.call_args_list[1:])
        assert "id=T1" in second and "after=C1" in second
        assert "id=T1" in third and "after=C2" in third
        (parsed,) = PRReviewer._parse_review_threads(threads)
        assert len(parsed.reply_bodies) == 3
        reason = PRReviewer("owner/repo", code_host=MagicMock())._unanswered_reason(parsed)
        assert reason is not None and "found it again" in reason

    @pytest.mark.parametrize("threads", [
        {"nodes": []},  # no pageInfo
        {"nodes": [], "pageInfo": None},
        {"nodes": [], "pageInfo": {"endCursor": None}},
        {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": None}},
        {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": ""}},
        _page(None),
        _page([None]),
        _page([{"id": "T1", "comments": None}]),
        _page([{"id": "T1", "comments": {"nodes": []}}]),
        _page([{"id": "T1", "comments": _page([None])}]),
        _page([{"comments": _page([], "C1")}]),  # more comments, but no id to ask with
    ])
    def test_incomplete_page_raises(self, threads: object) -> None:
        with pytest.raises(GitHubError, match="Could not read all review threads for PR #1"):
            self._threads({"repository": {"pullRequest": {"reviewThreads": threads}}})

    def test_repeated_cursor_raises(self) -> None:
        thread = {"id": "T1", "comments": _page([{"body": "x"}], "C1")}
        again = {"node": {"comments": _page([], "C1")}}
        for pages in (
            [self._thread_page([], "CUR")] * 2,
            [self._thread_page([thread]), again],
            [self._thread_page([thread]), {"node": None}],
        ):
            with pytest.raises(GitHubError, match="Could not read all review threads for PR #1"):
                self._threads(*pages)

    def test_errors_beside_data_raise(self) -> None:
        client = GitHubClient(repo="owner/repo")
        result = MagicMock(stdout=json.dumps({
            "data": self._thread_page([]), "errors": [{"message": "timeout"}],
        }))
        with (
            patch.object(client, "_run", return_value=result),
            pytest.raises(GitHubError, match="timeout"),
        ):
            client.get_pr_review_threads(1)

    def test_reply_check_fails_closed_on_a_failed_later_page(self) -> None:
        client = GitHubClient(repo="owner/repo")
        with (
            patch.object(client, "check_connectivity"),
            # Who the reviewer and the PR's author are is read first.
            patch.object(client, "get_viewer", return_value=REVIEWER),
            patch.object(client, "get_pr_meta", return_value=pr_meta()),
            patch.object(client, "_run", side_effect=[
                MagicMock(stdout=json.dumps({"data": self._thread_page([], "CUR")})),
                GitHubError("HTTP 502"),
            ]),
            pytest.raises(GitHubError, match="502"),
        ):
            PRReviewer("owner/repo", code_host=client).find_unreplied_comments(1)


class TestGetPrInfo:
    """Tests for GitHubClient.get_pr_info."""

    @pytest.mark.parametrize("run", [
        {"side_effect": GitHubError("fail")},
        {"return_value": MagicMock(stdout="not-json")},
        {"return_value": MagicMock(stdout="[]")},
    ])
    def test_failure_raises(self, run: dict[str, object]) -> None:
        client = GitHubClient(repo="owner/repo")

        with patch.object(client, "_run", **run), pytest.raises(GitHubError):
            client.get_pr_info(42)


class TestGetPrReviewBodies:
    """Tests for GitHubClient.get_pr_review_bodies."""

    def test_success_returns_bodies_in_order(self) -> None:
        """get_pr_review_bodies returns review body strings in order."""
        client = GitHubClient(repo="owner/repo")
        mock_result = MagicMock()
        mock_result.stdout = json.dumps({
            "reviews": [{"body": "first"}, {"body": "second"}],
        })

        with patch.object(client, "_run", return_value=mock_result) as mock_run:
            result = client.get_pr_review_bodies(42)

        assert result == ["first", "second"]
        cmd = mock_run.call_args[0][0]
        assert cmd == [
            "gh", "pr", "view", "42", "--repo", "owner/repo",
            "--json", "reviews",
        ]

    def test_missing_or_null_reviews_returns_empty(self) -> None:
        """A null/absent reviews key yields an empty list, not a crash."""
        client = GitHubClient(repo="owner/repo")
        mock_result = MagicMock()
        mock_result.stdout = json.dumps({"reviews": None})

        with patch.object(client, "_run", return_value=mock_result):
            result = client.get_pr_review_bodies(42)

        assert result == []

    def test_non_dict_entries_skipped_and_missing_body_empty(self) -> None:
        """Non-dict entries are filtered; a dict missing body yields ''."""
        client = GitHubClient(repo="owner/repo")
        mock_result = MagicMock()
        mock_result.stdout = json.dumps({
            "reviews": ["not-a-dict", {"body": None}, {"body": "kept"}],
        })

        with patch.object(client, "_run", return_value=mock_result):
            result = client.get_pr_review_bodies(42)

        assert result == ["", "kept"]

    def test_github_error_raises(self) -> None:
        """get_pr_review_bodies raises when the gh CLI fails."""
        client = GitHubClient(repo="owner/repo")

        with (
            patch.object(client, "_run", side_effect=GitHubError("fail")),
            pytest.raises(GitHubError, match="fail"),
        ):
            client.get_pr_review_bodies(42)

    def test_invalid_json_raises(self) -> None:
        """get_pr_review_bodies raises on malformed JSON."""
        client = GitHubClient(repo="owner/repo")
        mock_result = MagicMock()
        mock_result.stdout = "not-json"

        with (
            patch.object(client, "_run", return_value=mock_result),
            pytest.raises(GitHubError),
        ):
            client.get_pr_review_bodies(42)

    def test_no_repo_omits_flag(self) -> None:
        """get_pr_review_bodies omits --repo when no repo is configured."""
        client = GitHubClient(repo=None)
        mock_result = MagicMock()
        mock_result.stdout = json.dumps({"reviews": []})

        with patch.object(client, "_run", return_value=mock_result) as mock_run:
            result = client.get_pr_review_bodies(1)

        assert result == []
        cmd = mock_run.call_args[0][0]
        assert cmd == ["gh", "pr", "view", "1", "--json", "reviews"]
        assert "--repo" not in cmd


class TestGetPrComments:
    """Tests for GitHubClient.get_pr_comments."""

    def test_reads_every_page_with_authors(self) -> None:
        client = GitHubClient(repo="owner/repo")
        author = {"__typename": "Bot", "login": "app"}
        nodes = [{"body": "a", "author": author}, {"body": "b", "author": None}]
        pages = [_page(nodes[:1], "CUR"), _page(nodes[1:])]
        results = [
            MagicMock(stdout=json.dumps({"data": {"repository": {"pullRequest": {"comments": p}}}}))
            for p in pages
        ]
        with patch.object(client, "_run", side_effect=results) as run:
            assert client.get_pr_comments(7) == nodes
        first, second = (c.args[0] for c in run.call_args_list)
        assert "pr=7" in first and "author{__typename login}" in " ".join(first)
        assert "after=CUR" in second

    def test_raises_when_the_list_is_incomplete(self) -> None:
        client = GitHubClient(repo="owner/repo")
        result = MagicMock(stdout=json.dumps({"data": {"repository": {"pullRequest": None}}}))
        with (
            patch.object(client, "_run", return_value=result),
            pytest.raises(GitHubError, match="Could not read all comments for PR #7"),
        ):
            client.get_pr_comments(7)
        with pytest.raises(GitHubError, match="owner/repo"):
            GitHubClient(repo="bad").get_pr_comments(7)


class TestGetPermission:
    """Tests for GitHubClient.get_permission."""

    def test_reads_the_base_role(self) -> None:
        client = GitHubClient(repo="owner/repo")
        with patch.object(client, "_run", return_value=MagicMock(stdout="write\n")) as run:
            assert client.get_permission("a/b") == "write"
        assert run.call_args.args[0] == [
            "gh", "api", "repos/owner/repo/collaborators/a%2Fb/permission", "--jq", ".permission",
        ]

    def test_unknown_login_has_none(self) -> None:
        client = GitHubClient(repo="owner/repo")
        with patch.object(client, "_run", side_effect=GitHubError("gh: zed is not a user (HTTP 404)")):
            assert client.get_permission("zed") == "none"

    @pytest.mark.parametrize("error", [
        "gh: Resource not accessible by integration (HTTP 403)", "gh: Not Found (HTTP 404)", "timed out",
    ])
    def test_any_other_failure_raises_and_names_the_permission(self, error: str) -> None:
        client = GitHubClient(repo="owner/repo")
        with (
            patch.object(client, "_run", side_effect=GitHubError(error)),
            pytest.raises(GitHubError, match=r"@zed's permission .* metadata: read"),
        ):
            client.get_permission("zed")


class TestGetPrCommentBodies:
    """Tests for GitHubClient.get_pr_comment_bodies."""

    def test_success_returns_bodies_in_order(self) -> None:
        """get_pr_comment_bodies returns comment body strings in order."""
        client = GitHubClient(repo="owner/repo")
        mock_result = MagicMock()
        mock_result.stdout = json.dumps({
            "comments": [{"body": "alpha"}, {"body": "beta"}],
        })

        with patch.object(client, "_run", return_value=mock_result) as mock_run:
            result = client.get_pr_comment_bodies(42)

        assert result == ["alpha", "beta"]
        cmd = mock_run.call_args[0][0]
        assert cmd == [
            "gh", "pr", "view", "42", "--repo", "owner/repo",
            "--json", "comments",
        ]

    def test_missing_or_null_comments_returns_empty(self) -> None:
        """A null/absent comments key yields an empty list, not a crash."""
        client = GitHubClient(repo="owner/repo")
        mock_result = MagicMock()
        mock_result.stdout = json.dumps({"comments": None})

        with patch.object(client, "_run", return_value=mock_result):
            result = client.get_pr_comment_bodies(42)

        assert result == []

    def test_non_dict_entries_skipped_and_missing_body_empty(self) -> None:
        """Non-dict entries are filtered; a dict missing body yields ''."""
        client = GitHubClient(repo="owner/repo")
        mock_result = MagicMock()
        mock_result.stdout = json.dumps({
            "comments": [42, {"body": None}, {"body": "kept"}],
        })

        with patch.object(client, "_run", return_value=mock_result):
            result = client.get_pr_comment_bodies(42)

        assert result == ["", "kept"]

    def test_github_error_raises(self) -> None:
        """get_pr_comment_bodies raises when the gh CLI fails."""
        client = GitHubClient(repo="owner/repo")

        with (
            patch.object(client, "_run", side_effect=GitHubError("fail")),
            pytest.raises(GitHubError, match="fail"),
        ):
            client.get_pr_comment_bodies(42)

    def test_invalid_json_raises(self) -> None:
        """get_pr_comment_bodies raises on malformed JSON."""
        client = GitHubClient(repo="owner/repo")
        mock_result = MagicMock()
        mock_result.stdout = "not-json"

        with (
            patch.object(client, "_run", return_value=mock_result),
            pytest.raises(GitHubError),
        ):
            client.get_pr_comment_bodies(42)

    def test_no_repo_omits_flag(self) -> None:
        """get_pr_comment_bodies omits --repo when no repo is configured."""
        client = GitHubClient(repo=None)
        mock_result = MagicMock()
        mock_result.stdout = json.dumps({"comments": []})

        with patch.object(client, "_run", return_value=mock_result) as mock_run:
            result = client.get_pr_comment_bodies(1)

        assert result == []
        cmd = mock_run.call_args[0][0]
        assert cmd == ["gh", "pr", "view", "1", "--json", "comments"]
        assert "--repo" not in cmd


class TestCheckConnectivity:
    """Tests for GitHubClient.check_connectivity (reply-coverage fail-closed probe)."""

    def test_success_is_silent_and_probes_both_surfaces(self) -> None:
        """A reachable PR returns None and probes BOTH the REST and GraphQL APIs.

        The inline-thread data source is GraphQL while the overflow bodies are
        REST; a REST-only probe would miss a GraphQL-only outage, so both
        endpoints are exercised (see check_connectivity docstring).
        """
        client = GitHubClient(repo="owner/repo")
        mock_result = MagicMock()
        mock_result.stdout = json.dumps({"number": 42})

        with patch.object(client, "_run", return_value=mock_result) as mock_run:
            result = client.check_connectivity(42)

        assert result is None
        assert mock_run.call_count == 2
        rest_cmd = mock_run.call_args_list[0][0][0]
        assert rest_cmd == [
            "gh", "pr", "view", "42", "--repo", "owner/repo",
            "--json", "number",
        ]
        gql_cmd = mock_run.call_args_list[1][0][0]
        assert gql_cmd[:3] == ["gh", "api", "graphql"]
        assert "owner=owner" in gql_cmd
        assert "repo=repo" in gql_cmd
        assert "pr=42" in gql_cmd

    def test_rest_outage_propagates_github_error(self) -> None:
        """A REST-domain outage on the first probe is NOT swallowed — it raises."""
        client = GitHubClient(repo="owner/repo")

        with (
            patch.object(client, "_run", side_effect=GitHubError("rate limited")),
            pytest.raises(GitHubError),
        ):
            client.check_connectivity(42)

    def test_graphql_outage_propagates_github_error(self) -> None:
        """REST up but GraphQL down (separate failure domain) still fails closed.

        Regression guard for the fail-closed hole: a GraphQL-only outage must
        not pass the probe.
        """
        client = GitHubClient(repo="owner/repo")
        rest_ok = MagicMock()
        rest_ok.stdout = json.dumps({"number": 42})

        with (
            patch.object(
                client, "_run",
                side_effect=[rest_ok, GitHubError("graphql rate limited")],
            ) as mock_run,
            pytest.raises(GitHubError),
        ):
            client.check_connectivity(42)

        assert mock_run.call_count == 2
        assert mock_run.call_args_list[1][0][0][:3] == ["gh", "api", "graphql"]

    def test_no_repo_omits_flag_and_skips_graphql(self) -> None:
        """No repo: only the REST probe runs; the GraphQL probe is skipped.

        get_pr_review_threads raises without a valid repo, so the gate still
        fails closed.
        """
        client = GitHubClient(repo=None)
        mock_result = MagicMock()
        mock_result.stdout = json.dumps({"number": 1})

        with patch.object(client, "_run", return_value=mock_result) as mock_run:
            client.check_connectivity(1)

        assert mock_run.call_count == 1
        cmd = mock_run.call_args[0][0]
        assert cmd == ["gh", "pr", "view", "1", "--json", "number"]
        assert "--repo" not in cmd


class TestListIssuesLimit:
    """Verify list_issues passes --limit when provided."""

    def test_list_issues_passes_limit(self) -> None:
        client = GitHubClient(repo="owner/repo")
        mock_result = MagicMock()
        mock_result.stdout = "[]"

        with patch.object(client, "_run", return_value=mock_result) as mock_run:
            client.list_issues(limit=500)

        cmd = mock_run.call_args[0][0]
        limit_idx = cmd.index("--limit")
        assert cmd[limit_idx + 1] == "500"

    def test_list_issues_omits_limit_when_none(self) -> None:
        client = GitHubClient(repo="owner/repo")
        mock_result = MagicMock()
        mock_result.stdout = "[]"

        with patch.object(client, "_run", return_value=mock_result) as mock_run:
            client.list_issues()

        cmd = mock_run.call_args[0][0]
        assert "--limit" not in cmd


class TestCloseIssue:
    """Tests for GitHubClient.close_issue."""

    def test_close_issue_delegates_to_run(self) -> None:
        client = GitHubClient(repo="owner/repo")
        with patch.object(client, "_run") as mock_run:
            client.close_issue(42)

        mock_run.assert_called_once()
        cmd = mock_run.call_args[0][0]
        assert cmd[:4] == ["gh", "issue", "close", "42"]
        assert "--repo" in cmd

    def test_close_issue_with_comment(self) -> None:
        client = GitHubClient(repo="owner/repo")
        with patch.object(client, "_run") as mock_run:
            client.close_issue(42, comment="Duplicate of #1")

        cmd = mock_run.call_args[0][0]
        comment_idx = cmd.index("--comment")
        assert cmd[comment_idx + 1] == "Duplicate of #1"

    def test_close_issue_without_comment_omits_flag(self) -> None:
        client = GitHubClient(repo="owner/repo")
        with patch.object(client, "_run") as mock_run:
            client.close_issue(42)

        cmd = mock_run.call_args[0][0]
        assert "--comment" not in cmd

    def test_close_issue_no_repo_returns_early(self) -> None:
        client = GitHubClient(repo=None)
        with patch.object(client, "_run") as mock_run:
            client.close_issue(42)
        mock_run.assert_not_called()

    def test_close_issue_catches_github_error(self) -> None:
        client = GitHubClient(repo="owner/repo")
        with patch.object(client, "_run", side_effect=GitHubError("fail")):
            client.close_issue(42)  # should not raise


class TestCommentOnIssue:
    """Tests for GitHubClient.comment_on_issue."""

    def test_comment_on_issue_delegates_to_run(self) -> None:
        client = GitHubClient(repo="owner/repo")
        with patch.object(client, "_run") as mock_run:
            client.comment_on_issue(42, "Hello")

        mock_run.assert_called_once()
        cmd = mock_run.call_args[0][0]
        assert cmd[:4] == ["gh", "issue", "comment", "42"]
        body_idx = cmd.index("--body")
        assert cmd[body_idx + 1] == "Hello"

    def test_comment_on_issue_no_repo_returns_early(self) -> None:
        client = GitHubClient(repo=None)
        with patch.object(client, "_run") as mock_run:
            client.comment_on_issue(42, "Hello")
        mock_run.assert_not_called()

    def test_comment_on_issue_catches_github_error(self) -> None:
        client = GitHubClient(repo="owner/repo")
        with patch.object(client, "_run", side_effect=GitHubError("fail")):
            client.comment_on_issue(42, "Hello")  # should not raise
