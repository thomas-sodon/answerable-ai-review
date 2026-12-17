"""GitHubClient reads for trusted files and PR metadata (subprocess mocked)."""

from __future__ import annotations

import base64
import json
import subprocess
from unittest.mock import MagicMock, patch

import pytest

from answerable.github import BranchHead, FileContentError, GitHubClient, GitHubError, PRMeta, quote_path

SHA = "0123456789abcdef0123456789abcdef01234567"


def _out(stdout: str) -> MagicMock:
    result = MagicMock()
    result.stdout = stdout
    return result


def _file(text: bytes, **extra: object) -> str:
    body = {
        "type": "file", "encoding": "base64", "size": len(text),
        # GitHub wraps base64 at 60 characters.
        "content": "\n".join(base64.b64encode(text).decode()[i:i + 60] for i in range(0, 80, 60)),
    }
    body.update(extra)
    return json.dumps(body)


class TestHttpStatus:
    def test_run_records_the_http_status(self) -> None:
        client = GitHubClient(repo="o/r")
        error = subprocess.CalledProcessError(1, ["gh"], output="", stderr="gh: Not Found (HTTP 404)\n")
        with patch("answerable.github.subprocess.run", side_effect=error), pytest.raises(GitHubError) as exc:
            client._run(["gh", "api", "x"])
        assert exc.value.status == 404

    def test_no_status_without_one(self) -> None:
        client = GitHubClient(repo="o/r")
        with (
            patch("answerable.github.subprocess.run", side_effect=subprocess.TimeoutExpired("gh", 1)),
            pytest.raises(GitHubError) as exc,
        ):
            client._run(["gh", "api", "x"])
        assert exc.value.status is None


class TestDefaultBranchSha:
    def test_resolves_the_branch_then_its_commit(self) -> None:
        client = GitHubClient(repo="o/r")
        with patch.object(client, "_run", side_effect=[
            _out(json.dumps({"default_branch": "release/1.0"})), _out(SHA + "\n"),
        ]) as run:
            head = client.get_default_branch_sha()
        assert head == BranchHead(name="release/1.0", sha=SHA)
        assert run.call_args_list[0].args[0] == ["gh", "api", "repos/o/r"]
        # heads/<name>: a tag with the branch's name cannot stand in for it.
        assert run.call_args_list[1].args[0] == [
            "gh", "api", "-H", "Accept: application/vnd.github.sha",
            "repos/o/r/commits/heads/release/1.0",
        ]

    def test_branch_names_are_url_encoded(self) -> None:
        assert quote_path("feat/a b#1?x") == "feat/a%20b%231%3Fx"

    @pytest.mark.parametrize("repo_json", [
        "{}", '{"default_branch": ""}', '{"default_branch": 3}', '{"default_branch": "a\\nb"}', "[]", "nope",
    ])
    def test_unusable_branch_raises(self, repo_json: str) -> None:
        client = GitHubClient(repo="o/r")
        with patch.object(client, "_run", return_value=_out(repo_json)), pytest.raises(GitHubError):
            client.get_default_branch_sha()

    @pytest.mark.parametrize("sha", ["", "null", "abc", SHA.upper(), SHA + "0"])
    def test_unusable_commit_raises(self, sha: str) -> None:
        client = GitHubClient(repo="o/r")
        with (
            patch.object(client, "_run", side_effect=[_out('{"default_branch": "main"}'), _out(sha)]),
            pytest.raises(GitHubError),
        ):
            client.get_default_branch_sha()

    def test_needs_a_repo(self) -> None:
        with pytest.raises(GitHubError):
            GitHubClient(repo=None).get_default_branch_sha()
        with pytest.raises(GitHubError):
            GitHubClient(repo="no-slash").get_default_branch_sha()

    def test_errors_propagate(self) -> None:
        client = GitHubClient(repo="o/r")
        with patch.object(client, "_run", side_effect=GitHubError("HTTP 502", status=502)), pytest.raises(GitHubError):
            client.get_default_branch_sha()


class TestFileText:
    def test_reads_the_file_at_the_commit(self) -> None:
        client = GitHubClient(repo="o/r")
        with patch.object(client, "_run", return_value=_out(_file(b"[review]\nmax_files = 3\n"))) as run:
            text = client.get_file_text("ci dir/answerable.toml", SHA)
        assert text == "[review]\nmax_files = 3\n"
        assert run.call_args.args[0] == ["gh", "api", f"repos/o/r/contents/ci%20dir/answerable.toml?ref={SHA}"]

    def test_404_means_absent(self) -> None:
        client = GitHubClient(repo="o/r")
        with patch.object(client, "_run", side_effect=GitHubError("Not Found", status=404)):
            assert client.get_file_text("answerable.toml", SHA) is None

    @pytest.mark.parametrize("status", [403, 500, None])
    def test_other_errors_raise(self, status: int | None) -> None:
        client = GitHubClient(repo="o/r")
        with (
            patch.object(client, "_run", side_effect=GitHubError("x", status=status)),
            pytest.raises(GitHubError),
        ):
            client.get_file_text("answerable.toml", SHA)

    @pytest.mark.parametrize("body", [
        "[]",  # a directory
        json.dumps({"type": "symlink", "target": "../x", "size": 1}),
        json.dumps({"type": "submodule", "size": 0}),
        _file(b"x", encoding="none"),
        _file(b"x", content=None),
        _file(b"x", size="1"),
        _file(b"x", content="!!!not base64!!!"),
        _file(b"\xff\xfe not utf-8"),
        "not json",
    ])
    def test_anything_but_a_plain_utf8_file_raises(self, body: str) -> None:
        client = GitHubClient(repo="o/r")
        with patch.object(client, "_run", return_value=_out(body)), pytest.raises(GitHubError):
            client.get_file_text("answerable.toml", SHA)

    @pytest.mark.parametrize(("body", "reason"), [
        ("[]", "not a file"),
        (json.dumps({"type": "symlink", "target": "../x", "size": 1}), "not a file"),
        (_file(b"x" * 11), "too large"),
        (_file(b"x", encoding="none"), "not base64"),
        (_file(b"x", content="!!!not base64!!!"), "not base64"),
        (_file(b"\xff\xfe x"), "not UTF-8 text"),
    ])
    def test_a_file_that_is_not_usable_text_says_why(self, body: str, reason: str) -> None:
        client = GitHubClient(repo="o/r")
        with patch.object(client, "_run", return_value=_out(body)), pytest.raises(FileContentError) as exc:
            client.get_file_text("REVIEW.md", SHA, max_bytes=10)
        assert exc.value.reason == reason

    @pytest.mark.parametrize("body", [_file(b"x", size="1"), "not json"])
    def test_a_bad_answer_is_not_a_content_problem(self, body: str) -> None:
        client = GitHubClient(repo="o/r")
        with patch.object(client, "_run", return_value=_out(body)), pytest.raises(GitHubError) as exc:
            client.get_file_text("REVIEW.md", SHA)
        assert not isinstance(exc.value, FileContentError)

    @pytest.mark.parametrize("status", [403, 500, None])
    def test_an_api_failure_is_not_a_content_problem(self, status: int | None) -> None:
        client = GitHubClient(repo="o/r")
        with (
            patch.object(client, "_run", side_effect=GitHubError("x", status=status)),
            pytest.raises(GitHubError) as exc,
        ):
            client.get_file_text("REVIEW.md", SHA)
        assert not isinstance(exc.value, FileContentError)

    def test_size_cap_is_checked_before_and_after_decoding(self) -> None:
        client = GitHubClient(repo="o/r")
        with patch.object(client, "_run", return_value=_out(_file(b"x" * 11))), pytest.raises(GitHubError, match="limit"):
            client.get_file_text("a.toml", SHA, max_bytes=10)
        lying = _file(b"x" * 11, size=1)
        with patch.object(client, "_run", return_value=_out(lying)), pytest.raises(GitHubError, match="limit"):
            client.get_file_text("a.toml", SHA, max_bytes=10)

    @pytest.mark.parametrize("path", ["../secrets", "/etc/passwd", "a//b", ""])
    def test_bad_paths_are_refused_without_a_call(self, path: str) -> None:
        client = GitHubClient(repo="o/r")
        with patch.object(client, "_run") as run, pytest.raises(GitHubError):
            client.get_file_text(path, SHA)
        run.assert_not_called()

    @pytest.mark.parametrize("sha", ["main", "HEAD", "", "0" * 39])
    def test_only_a_commit_id_is_a_ref(self, sha: str) -> None:
        client = GitHubClient(repo="o/r")
        with patch.object(client, "_run") as run, pytest.raises(GitHubError):
            client.get_file_text("answerable.toml", sha)
        run.assert_not_called()


class TestPrMeta:
    def test_fields(self) -> None:
        client = GitHubClient(repo="o/r")
        data = {
            "title": "T", "body": "B", "isDraft": True,
            "labels": [{"name": "ai-review"}, {"name": 3}, "x"],
            "author": {"login": "app/dependabot", "is_bot": True},
            "baseRefName": "main", "headRefOid": SHA, "headRefName": "feat",
            "isCrossRepository": False,
        }
        with patch.object(client, "_run", return_value=_out(json.dumps(data))) as run:
            meta = client.get_pr_meta(7)
        assert meta == PRMeta(
            title="T", body="B", is_draft=True, labels=("ai-review",),
            author_login="app/dependabot", author_is_bot=True, base_ref="main",
            head_sha=SHA, head_ref="feat", is_cross_repository=False,
        )
        cmd = run.call_args.args[0]
        assert cmd[:4] == ["gh", "pr", "view", "7"]
        assert "files" not in cmd[-1].split(",")

    def test_missing_or_odd_fields_are_unknown(self) -> None:
        client = GitHubClient(repo="o/r")
        data = {"title": None, "isDraft": "yes", "author": None, "isCrossRepository": "true", "labels": None}
        with patch.object(client, "_run", return_value=_out(json.dumps(data))):
            meta = client.get_pr_meta(7)
        assert meta == PRMeta()

    def test_errors_raise(self) -> None:
        client = GitHubClient(repo="o/r")
        with patch.object(client, "_run", return_value=_out("[]")), pytest.raises(GitHubError):
            client.get_pr_meta(7)


def _closing(nodes: object) -> str:
    return json.dumps({"data": {"repository": {"pullRequest": {
        "closingIssuesReferences": {"nodes": nodes},
    }}}})


class TestClosingIssueRefs:
    def test_reads_numbers_and_repositories(self) -> None:
        from answerable.github import IssueRef

        client = GitHubClient(repo="o/r")
        nodes = [
            {"number": 3, "repository": {"nameWithOwner": "o/r"}},
            {"number": 9, "repository": {"nameWithOwner": "other/lib"}},
            {"number": True, "repository": {"nameWithOwner": "o/r"}},  # not a number
            {"number": 4},  # no repository
            "junk",
        ]
        with patch.object(client, "_run", return_value=_out(_closing(nodes))) as run:
            refs = client.get_closing_issue_refs(12)
        assert refs == [IssueRef(3, "o/r"), IssueRef(9, "other/lib")]
        cmd = run.call_args.args[0]
        assert cmd[:3] == ["gh", "api", "graphql"]
        assert "closingIssuesReferences(first:25)" in cmd[4]
        assert cmd[cmd.index("-F"):cmd.index("-F") + 2] == ["-F", "pr=12"]

    @pytest.mark.parametrize("stdout", [
        json.dumps({"data": {"repository": None}}),
        json.dumps({"data": {"repository": []}}),
        json.dumps({"data": {"repository": {"pullRequest": {"closingIssuesReferences": {}}}}}),
        json.dumps({"errors": [{"message": "no"}], "data": {}}),
        "not json",
    ])
    def test_a_malformed_reply_raises(self, stdout: str) -> None:
        client = GitHubClient(repo="o/r")
        with patch.object(client, "_run", return_value=_out(stdout)), pytest.raises(GitHubError):
            client.get_closing_issue_refs(12)

    def test_needs_a_valid_repository(self) -> None:
        with pytest.raises(GitHubError):
            GitHubClient(repo="not a repo").get_closing_issue_refs(1)


class TestGetIssue:
    def test_reads_the_title_and_body(self) -> None:
        from answerable.github import IssueText

        client = GitHubClient(repo="o/r")
        reply = json.dumps({"title": "Crash on empty input", "body": "Steps: ..."})
        with patch.object(client, "_run", return_value=_out(reply)) as run:
            issue = client.get_issue(7)
        assert issue == IssueText(7, "Crash on empty input", "Steps: ...")
        assert run.call_args.args[0] == ["gh", "api", "repos/o/r/issues/7"]

    def test_a_missing_body_is_empty(self) -> None:
        client = GitHubClient(repo="o/r")
        with patch.object(client, "_run", return_value=_out(json.dumps({"title": None, "body": None}))):
            issue = client.get_issue(7)
        assert (issue.title, issue.body) == ("", "")

    @pytest.mark.parametrize("number", [0, -1, True, "7"])
    def test_refuses_what_is_not_an_issue_number(self, number: object) -> None:
        client = GitHubClient(repo="o/r")
        with patch.object(client, "_run") as run, pytest.raises(GitHubError):
            client.get_issue(number)  # type: ignore[arg-type]
        run.assert_not_called()

    def test_a_reply_that_is_not_an_object_raises(self) -> None:
        client = GitHubClient(repo="o/r")
        with patch.object(client, "_run", return_value=_out("[]")), pytest.raises(GitHubError):
            client.get_issue(7)
