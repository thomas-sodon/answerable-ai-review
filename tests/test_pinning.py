"""Pinning a review to one head commit, and checking the checkout."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from answerable.github import GitHubClient, GitHubError
from answerable.pinning import (
    DIFF_ATTEMPTS,
    HeadMovedError,
    checkout_state,
    fetch_pinned_diff,
    is_commit_sha,
    read_head,
    refused_commit,
)

SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40


def _host(*heads: object) -> MagicMock:
    host = MagicMock()
    host.get_pr_diff.return_value = "diff"
    host.get_pr_head_sha.side_effect = list(heads)
    return host


def test_is_commit_sha() -> None:
    assert is_commit_sha(SHA_A)
    assert is_commit_sha("0" * 64)
    assert not is_commit_sha("A" * 40)
    assert not is_commit_sha("a" * 39)
    assert not is_commit_sha(None)
    assert not is_commit_sha(MagicMock())


def test_read_head_is_none_when_the_host_cannot_say() -> None:
    assert read_head(object(), 1) is None
    assert read_head(MagicMock(), 1) is None  # a test double's answer is not a commit
    host = MagicMock()
    host.get_pr_head_sha.return_value = SHA_A
    assert read_head(host, 1) == SHA_A


def test_a_steady_head_pins_the_diff() -> None:
    host = _host(SHA_A, SHA_A)
    assert fetch_pinned_diff(host, 7) == ("diff", SHA_A)
    host.get_pr_diff.assert_called_once_with(7)


def test_a_moved_head_fetches_the_diff_again() -> None:
    host = _host(SHA_A, SHA_B, SHA_B)
    assert fetch_pinned_diff(host, 7) == ("diff", SHA_B)
    assert host.get_pr_diff.call_count == 2


def test_a_head_that_keeps_moving_fails_the_run() -> None:
    host = _host(SHA_A, SHA_B, SHA_C, SHA_A, SHA_B)
    with pytest.raises(HeadMovedError):
        fetch_pinned_diff(host, 7)
    assert host.get_pr_diff.call_count == DIFF_ATTEMPTS


def test_an_unknown_head_reads_the_diff_once() -> None:
    host = MagicMock()
    host.get_pr_diff.return_value = "diff"
    assert fetch_pinned_diff(host, 7) == ("diff", None)
    host.get_pr_diff.assert_called_once_with(7)


def test_a_failed_head_read_is_an_error() -> None:
    host = MagicMock()
    host.get_pr_head_sha.side_effect = GitHubError("HTTP 502")
    with pytest.raises(GitHubError):
        fetch_pinned_diff(host, 7)


def test_head_moved_is_a_github_error() -> None:
    assert issubclass(HeadMovedError, GitHubError)


def test_client_reads_the_head_commit() -> None:
    client = GitHubClient("o/r")
    done = subprocess.CompletedProcess([], 0, stdout=json.dumps({"headRefOid": SHA_A}), stderr="")
    with pytest.MonkeyPatch.context() as mp:
        run = MagicMock(return_value=done)
        mp.setattr(subprocess, "run", run)
        assert client.get_pr_head_sha(5) == SHA_A
    assert "headRefOid" in run.call_args.args[0]


@pytest.mark.parametrize("stdout", ['{"headRefOid": "nope"}', "{}", '{"headRefOid": null}'])
def test_client_refuses_a_head_that_is_not_a_commit(stdout: str) -> None:
    client = GitHubClient("o/r")
    done = subprocess.CompletedProcess([], 0, stdout=stdout, stderr="")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(subprocess, "run", MagicMock(return_value=done))
        with pytest.raises(GitHubError):
            client.get_pr_head_sha(5)


def test_commit_refusals_are_recognised() -> None:
    def refusal(answer: str, status: int | None = 422) -> GitHubError:
        return GitHubError(
            f"gh command failed (exit 1): ['gh', 'api']\nstderr: gh: Validation Failed (HTTP 422)\n{answer}",
            status=status,
        )

    assert refused_commit(refusal('stdout: {"errors":["No commit found for SHA: abc"]}'))
    assert refused_commit(refusal('stdout: {"errors":[{"field":"commit_id","code":"invalid"}]}'))
    assert not refused_commit(refusal('stdout: {"errors":["Body is too long"]}'))
    assert not refused_commit(refusal("commit_id", status=502))


# -- The checkout ---------------------------------------------------------------------


def _git(root: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
         "-c", "commit.gpgsign=false", *args],
        capture_output=True, text=True, check=True,
    )
    return done.stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "a.txt").write_text("1\n")
    _git(tmp_path, "add", "a.txt")
    _git(tmp_path, "commit", "-q", "-m", "base")
    return tmp_path


def test_checkout_at_the_head(repo: Path) -> None:
    head = _git(repo, "rev-parse", "HEAD")
    assert checkout_state(repo, head) == "head"


def test_checkout_at_the_merge_commit(repo: Path) -> None:
    _git(repo, "checkout", "-q", "-b", "feature")
    (repo / "b.txt").write_text("2\n")
    _git(repo, "add", "b.txt")
    _git(repo, "commit", "-q", "-m", "feature")
    pr_head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")
    (repo / "c.txt").write_text("3\n")
    _git(repo, "add", "c.txt")
    _git(repo, "commit", "-q", "-m", "main moves")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge", "feature")
    assert checkout_state(repo, pr_head) == "merge"
    # The first parent is the base branch, not the head.
    base = _git(repo, "rev-parse", "HEAD^1")
    assert checkout_state(repo, base) == "other"


def test_checkout_of_other_code(repo: Path) -> None:
    assert checkout_state(repo, SHA_A) == "other"


def test_checkout_that_cannot_be_read(tmp_path: Path) -> None:
    assert checkout_state(tmp_path / "missing", SHA_A) == "unknown"
    assert checkout_state(tmp_path, None) == "unknown"
