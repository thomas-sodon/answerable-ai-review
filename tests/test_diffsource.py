"""The diff built from the list of changed files when GitHub refuses the diff (HTTP 406)."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from answerable.diffsource import DiffReader, diff_from_files
from answerable.github import (
    MAX_LISTED_COMMITS,
    CommitRecord,
    DiffTooLargeError,
    GitHubClient,
    GitHubError,
    PRFile,
    PRFileList,
    diff_too_large,
)
from answerable.identity import Actor
from answerable.shard import chunk_paths, split_file_chunks

PATCH = "@@ -1,2 +1,2 @@\n context\n-old\n+new"
GH_406 = (
    "could not find pull request diff: HTTP 406: Sorry, the diff exceeded the maximum number "
    "of files (300). Consider using 'List pull requests files' API or locally cloning the "
    "repository instead. (https://api.github.com/repos/o/r/pulls/5)"
)


class TestDiffFromFiles:
    def test_modified_added_removed_and_renamed(self) -> None:
        listing = PRFileList(files=(
            PRFile("a.py", "modified", patch=PATCH, changes=2),
            PRFile("new.py", "added", patch="@@ -0,0 +1 @@\n+x", changes=1),
            PRFile("gone.py", "removed", patch="@@ -1 +0,0 @@\n-x", changes=1),
            PRFile("dst.py", "renamed", previous_path="src.py", patch=PATCH, changes=2),
        ), total=4)
        built = diff_from_files(listing)
        chunks = split_file_chunks(built.text)
        assert [chunk_paths(c) for c in chunks] == [
            ("a.py",), ("new.py",), ("gone.py",), ("dst.py", "src.py"),
        ]
        assert chunks[0] == f"diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n{PATCH}\n"
        assert "--- /dev/null\n+++ b/new.py\n" in chunks[1]
        assert "--- a/gone.py\n+++ /dev/null\n" in chunks[2]
        assert "rename from src.py\nrename to dst.py\n" in chunks[3]
        assert built.coverage.complete and built.coverage.files == 0

    def test_a_file_without_a_patch_is_omitted(self) -> None:
        listing = PRFileList(files=(
            PRFile("big.py", "modified", patch=None, changes=5000),
            PRFile("image.png", "added", patch=None, changes=0),
        ), total=2)
        built = diff_from_files(listing)
        assert built.coverage.omitted == [("big.py", "no-patch")]
        assert split_file_chunks(built.text) == [
            "diff --git a/image.png b/image.png\n--- /dev/null\n+++ b/image.png\n",
        ]
        assert built.coverage.files == 1 and not built.coverage.complete

    def test_files_past_the_list_are_unlisted(self) -> None:
        built = diff_from_files(PRFileList(files=(PRFile("a.py", patch=PATCH, changes=2),), total=3001))
        assert built.coverage.unlisted == 3000
        assert built.coverage.count("api-limit") == 3000

    @pytest.mark.parametrize("name", [
        "a.py\ndiff --git a/x b/x", 'quote".py', "back\\slash.py", " lead.py", "tab\t.py", "nul\x00.py",
    ])
    def test_a_name_that_cannot_be_written_is_omitted(self, name: str) -> None:
        built = diff_from_files(PRFileList(files=(PRFile(name, patch=PATCH, changes=2),), total=1))
        assert built.text == ""
        assert built.coverage.omitted == [(name, "file-name")]

    def test_an_unsafe_old_name_is_omitted(self) -> None:
        file = PRFile("ok.py", "renamed", previous_path="x\n+++ b/evil", patch=PATCH, changes=2)
        assert diff_from_files(PRFileList(files=(file,))).coverage.omitted == [("ok.py", "file-name")]

    @pytest.mark.parametrize("patch", [
        "not a hunk\n+x",
        "@@ -1 +1 @@\n+x\ndiff --git a/evil b/evil\n+y",
        "@@ -1 +1 @@\n+x\n+++ b/evil\nplain",
    ])
    def test_a_patch_that_could_start_another_file_is_omitted(self, patch: str) -> None:
        built = diff_from_files(PRFileList(files=(PRFile("a.py", patch=patch, changes=2),)))
        assert built.text == ""
        assert built.coverage.omitted == [("a.py", "no-patch")]

    def test_removed_and_added_header_lookalikes_stay_lines(self) -> None:
        patch = "@@ -1,2 +1,2 @@\n--- a/evil\n+++ b/evil"
        built = diff_from_files(PRFileList(files=(PRFile("a.py", patch=patch, changes=2),)))
        assert [chunk_paths(c) for c in split_file_chunks(built.text)] == [("a.py",)]

    def test_odd_characters_inside_lines_are_kept(self) -> None:
        patch = "@@ -1 +1 @@\n+a\x0cb\u2028c\n\\ No newline at end of file"
        built = diff_from_files(PRFileList(files=(PRFile("a.py", patch=patch, changes=1),)))
        assert len(split_file_chunks(built.text)) == 1
        assert built.coverage.complete

    def test_every_listed_path_is_kept_with_the_files_left_out(self) -> None:
        listing = PRFileList(files=(
            PRFile("a.py", patch=PATCH, changes=2),
            PRFile("package-lock.json", patch=None, changes=40000),
            PRFile("CODEOWNERS", patch="not a hunk\n+x", changes=2),
            PRFile("ci.yml", "renamed", previous_path=".github/workflows/ci.yml", patch=None, changes=900),
            PRFile('quote".toml', patch=PATCH, changes=2),
            PRFile("image.png", "added", patch=None, changes=0),
        ), total=6)
        built = diff_from_files(listing)
        assert [path for path, _ in built.coverage.omitted] == [
            "package-lock.json", "CODEOWNERS", "ci.yml", 'quote".toml',
        ]
        assert built.paths == {
            "a.py", "package-lock.json", "CODEOWNERS", "ci.yml", ".github/workflows/ci.yml",
            'quote".toml', "image.png",
        }


class FakeHost:
    def __init__(self, diff: object, listing: PRFileList | None = None) -> None:
        self.diff = diff
        self.listing = listing or PRFileList()
        self.file_reads = 0

    def get_pr_diff(self, pr_number: int) -> str:
        if isinstance(self.diff, BaseException):
            raise self.diff
        return str(self.diff)

    def get_pr_files(self, pr_number: int) -> PRFileList:
        self.file_reads += 1
        return self.listing


class TestDiffReader:
    def test_reads_the_diff(self) -> None:
        reader = DiffReader(FakeHost("diff text"))
        assert reader.read(1) == "diff text"
        assert not reader.from_files and reader.listed.complete

    def test_falls_back_on_406(self) -> None:
        listing = PRFileList(files=(PRFile("a.py", patch=PATCH, changes=2),), total=400)
        host = FakeHost(DiffTooLargeError(GH_406, status=406), listing)
        reader = DiffReader(host)
        text = reader.read(1)
        assert text.startswith("diff --git a/a.py b/a.py\n")
        assert reader.from_files and reader.listed.unlisted == 399
        assert reader.paths == {"a.py"}
        # A later read starts clean.
        host.diff = "small"
        assert reader.read(1) == "small" and reader.listed.unlisted == 0
        assert reader.paths == frozenset()

    @pytest.mark.parametrize("error", [GitHubError("HTTP 500", status=500), RuntimeError("boom")])
    def test_other_errors_propagate(self, error: BaseException) -> None:
        host = FakeHost(error)
        with pytest.raises(type(error)):
            DiffReader(host).read(1)
        assert host.file_reads == 0


def _out(payload: object) -> MagicMock:
    result = MagicMock()
    result.stdout = json.dumps(payload) if not isinstance(payload, str) else payload
    return result


class TestClient:
    def test_406_from_gh_pr_diff(self) -> None:
        client = GitHubClient(repo="o/r")
        with patch.object(client, "_run", side_effect=GitHubError(GH_406)), \
                pytest.raises(DiffTooLargeError) as caught:
            client.get_pr_diff(5)
        assert caught.value.status == 406 and diff_too_large(caught.value)

    def test_other_diff_errors_are_kept(self) -> None:
        client = GitHubClient(repo="o/r")
        error = GitHubError("HTTP 404: Not Found", status=404)
        with patch.object(client, "_run", side_effect=error), pytest.raises(GitHubError) as caught:
            client.get_pr_diff(5)
        assert not diff_too_large(caught.value)
        assert not diff_too_large(RuntimeError("HTTP 406"))

    def test_files_are_read_page_by_page(self) -> None:
        client = GitHubClient(repo="o/r")
        page1 = [{"filename": f"f{i}.py", "status": "modified", "patch": PATCH, "changes": 2} for i in range(100)]
        page2 = [{"filename": "new.py", "status": "renamed", "previous_filename": "old.py", "changes": 0}]
        calls = [_out({"changedFiles": 101}), _out(page1), _out(page2)]
        with patch.object(client, "_run", side_effect=calls) as run:
            listing = client.get_pr_files(5)
        assert listing.total == 101 and len(listing.files) == 101
        assert listing.files[-1] == PRFile("new.py", "renamed", "old.py", None, 0)
        endpoints = [c[0][0][-1] for c in run.call_args_list[1:]]
        assert endpoints == [
            "repos/o/r/pulls/5/files?per_page=100&page=1", "repos/o/r/pulls/5/files?per_page=100&page=2",
        ]

    def test_files_stop_at_the_api_cap(self) -> None:
        client = GitHubClient(repo="o/r")
        full = _out([{"filename": "a.py", "patch": PATCH, "changes": 2}] * 100)
        with patch.object(client, "_run", side_effect=[_out({"changedFiles": 5000})] + [full] * 30) as run:
            listing = client.get_pr_files(5)
        assert run.call_count == 31 and len(listing.files) == 3000 and listing.total == 5000

    @pytest.mark.parametrize("page", [{"x": 1}, [{"status": "added"}], ["a.py"]])
    def test_a_malformed_file_page_fails(self, page: Any) -> None:
        client = GitHubClient(repo="o/r")
        with patch.object(client, "_run", side_effect=[_out({"changedFiles": 1}), _out(page)]), \
                pytest.raises(GitHubError):
            client.get_pr_files(5)

    def test_commits(self) -> None:
        client = GitHubClient(repo="o/r")
        commits = [
            {"sha": "a" * 40, "author": {"login": "dependabot[bot]", "type": "Bot"},
             "committer": {"login": "web-flow", "type": "User"},
             "commit": {"verification": {"verified": True}}},
            {"sha": "b" * 40, "author": None, "committer": {"login": "Octo", "type": "User"},
             "commit": {"verification": {"verified": "yes"}}},
        ]
        with patch.object(client, "_run", return_value=_out(commits)):
            records = client.get_pr_commits(5)
        assert records == [
            CommitRecord("a" * 40, Actor("dependabot[bot]", True), Actor("web-flow", False), True),
            CommitRecord("b" * 40, None, Actor("octo", False), False),
        ]

    def test_too_many_commits_fail(self) -> None:
        client = GitHubClient(repo="o/r")
        full = _out([{"sha": "a" * 40, "commit": {}}] * 100)
        with patch.object(client, "_run", side_effect=[full, full, full]), \
                pytest.raises(GitHubError, match=str(MAX_LISTED_COMMITS)):
            client.get_pr_commits(5)

    @pytest.mark.parametrize("page", [{"x": 1}, [{"author": None}], [None]])
    def test_a_malformed_commit_page_fails(self, page: Any) -> None:
        client = GitHubClient(repo="o/r")
        with patch.object(client, "_run", return_value=_out(page)), pytest.raises(GitHubError):
            client.get_pr_commits(5)
