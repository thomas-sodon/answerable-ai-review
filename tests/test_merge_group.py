"""merge_group runs: the pull request comes from the merge queue branch, and
every mode runs the replies check (answerable.events, rule S7).

Attack cases: a branch name that only looks like a queue branch, two
sources that disagree, and a pr-number that is not the queue's.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from answerable import cli
from answerable.events import (
    EventError,
    event_name,
    merge_group_refs,
    merge_queue_pr,
    read_payload,
)
from answerable.github import BranchHead, GitHubError
from answerable.review import ReviewThread, UnrepliedComments
from answerable.sdk import RunStats

SHA = "0123456789abcdef0123456789abcdef01234567"
REF = f"refs/heads/gh-readonly-queue/main/pr-12-{SHA}"


class TestMergeQueuePr:
    @pytest.mark.parametrize("refs", [
        [REF], [REF.removeprefix("refs/heads/")], [REF, REF],
        [REF, REF.removeprefix("refs/heads/")],
        [f"refs/heads/gh-readonly-queue/release/2.x/pr-12-{SHA}"],
    ])
    def test_one_pull_request(self, refs: list[object]) -> None:
        assert merge_queue_pr(refs) == 12

    @pytest.mark.parametrize("refs", [
        [],
        ["refs/heads/main"],
        [f"refs/heads/gh-readonly-queue/main/pr-12-{SHA[:-1]}"],
        [f"refs/heads/gh-readonly-queue/main/pr-12-{SHA.upper()}"],
        [f"refs/heads/gh-readonly-queue/pr-12-{SHA}"],                      # no base
        [f"refs/heads/feature/gh-readonly-queue/main/pr-12-{SHA}"],         # not at the start
        [f"refs/tags/gh-readonly-queue/main/pr-12-{SHA}"],
        [f"{REF}\n"],
        [f"refs/heads/gh-readonly-queue/main/pr-\u0661\u0662-{SHA}"],       # non-ASCII digits
        [f"refs/heads/gh-readonly-queue/main/pr-0-{SHA}"],
        [f"refs/heads/gh-readonly-queue/main/pr-1234567890-{SHA}"],
        [REF, f"refs/heads/gh-readonly-queue/main/pr-13-{SHA}"],            # disagree
        [REF, "refs/heads/main"],                                           # one does not match
        [REF, None], [3],
    ])
    def test_anything_else_names_none(self, refs: list[object]) -> None:
        assert merge_queue_pr(refs) is None


class TestEventReads:
    def test_event_name(self) -> None:
        assert event_name({"GITHUB_EVENT_NAME": "merge_group"}) == "merge_group"
        assert event_name({"GITHUB_EVENT_NAME": "Merge Group!"}) is None
        assert event_name({}) is None

    def test_refs_from_the_payload_and_the_environment(self, tmp_path: Path) -> None:
        path = tmp_path / "event.json"
        path.write_text(json.dumps({"merge_group": {"head_ref": REF}}))
        env = {"GITHUB_EVENT_PATH": str(path), "GITHUB_REF": REF}
        assert merge_group_refs(env) == [REF, REF]
        path.write_text(json.dumps({"merge_group": {}}))
        assert merge_group_refs(env) == [REF]
        assert merge_group_refs({"GITHUB_REF": REF}) == [REF]
        path.write_text(json.dumps({"merge_group": {"head_ref": None}}))
        assert merge_queue_pr(merge_group_refs(env)) is None

    def test_a_payload_that_cannot_be_read_raises(self, tmp_path: Path) -> None:
        path = tmp_path / "event.json"
        path.write_text("[1]")
        with pytest.raises(EventError):
            read_payload(str(path))
        with pytest.raises(EventError):
            merge_group_refs({"GITHUB_EVENT_PATH": str(tmp_path / "missing")})


class _Branch:
    def get_default_branch_sha(self) -> BranchHead:
        return BranchHead(name="main", sha=SHA)

    def get_file_text(self, path: str, sha: str, *, max_bytes: int = 0) -> str | None:
        return None


def _thread() -> ReviewThread:
    return ReviewThread(thread_id="T", comment_id=1, path="a.py", body="🐛 **Bug**", all_bodies="")


def _main(
    tmp_path: Path, *argv: str, env: dict[str, str] | None = None, head_ref: object = REF,
    unreplied: UnrepliedComments | None = None, replies_error: BaseException | None = None,
) -> tuple[int, dict[str, Any], MagicMock]:
    record = tmp_path / "run.json"
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"merge_group": {"head_ref": head_ref}}))
    reviewer = MagicMock(stats=RunStats())
    reviewer.findings_seen = False
    if replies_error is not None:
        reviewer.find_unreplied_comments.side_effect = replies_error
    else:
        reviewer.find_unreplied_comments.return_value = unreplied or UnrepliedComments()
    environ = {
        "GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "merge_group",
        "GITHUB_EVENT_PATH": str(event), "GITHUB_REF": REF, **(env or {}),
    }
    with (
        patch.object(sys, "argv", ["answerable", "--repo", "o/r", "--run-record", str(record), *argv]),
        patch.dict("os.environ", environ),
        patch("answerable.cli._load_review_defaults", return_value={}),
        patch("answerable.cli._config_host", return_value=_Branch()),
        patch("answerable.cli.PRReviewer", return_value=reviewer),
    ):
        try:
            cli.main()
            code = 0
        except SystemExit as exc:
            code = int(exc.code or 0)
    return code, json.loads(record.read_text()), reviewer


class TestCli:
    @pytest.mark.parametrize("argv", [
        (), ("--mode", "replies"), ("--mode", "review"), ("--mode", "review", "--dry-run"),
        ("--mode", "review", "--missing-anthropic-credential"), ("--mode", "command"),
    ])
    def test_every_mode_checks_the_replies_of_the_queued_pr(
        self, tmp_path: Path, argv: tuple[str, ...],
    ) -> None:
        code, record, reviewer = _main(tmp_path, *argv)
        assert code == 0
        reviewer.find_unreplied_comments.assert_called_once_with(12)
        reviewer.review.assert_not_called()
        assert (record["mode"], record["pr"], record["event"]) == ("replies", 12, "merge_group")
        assert record["sessions"] == 0

    def test_an_unanswered_finding_fails(self, tmp_path: Path) -> None:
        code, record, _ = _main(tmp_path, unreplied=UnrepliedComments(inline=[_thread()]))
        assert code == 1 and record["result"] == "failed-unanswered"

    def test_observe_applies(self, tmp_path: Path) -> None:
        code, record, _ = _main(tmp_path, "--observe", unreplied=UnrepliedComments(inline=[_thread()]))
        assert code == 0 and record["result"] == "observe-would-fail"

    def test_on_error_warn_never_applies(self, tmp_path: Path) -> None:
        code, record, _ = _main(tmp_path, "--on-error", "warn", replies_error=GitHubError("down"))
        assert code == 1 and record["result"] == "failed-error"

    @pytest.mark.parametrize(("argv", "env", "head_ref"), [
        ((), {"GITHUB_REF": "refs/heads/main"}, REF),
        ((), {}, f"refs/heads/gh-readonly-queue/main/pr-13-{SHA}"),
        ((), {"GITHUB_REF": ""}, "refs/heads/main"),
        ((), {"GITHUB_REF": ""}, None),
        (("--pr", "13"), {}, REF),
        ((), {"GITHUB_EVENT_PATH": "/nonexistent/event.json"}, REF),
    ])
    def test_no_single_pull_request_fails(
        self, tmp_path: Path, argv: tuple[str, ...], env: dict[str, str], head_ref: object,
    ) -> None:
        code, record, reviewer = _main(tmp_path, *argv, env=env, head_ref=head_ref)
        assert code == 1
        assert (record["result"], record["failure_reason"]) == ("failed-error", "MergeGroupError")
        reviewer.find_unreplied_comments.assert_not_called()

    def test_a_matching_pr_number_is_fine(self, tmp_path: Path) -> None:
        code, _, reviewer = _main(tmp_path, "--pr", "12")
        assert code == 0
        reviewer.find_unreplied_comments.assert_called_once_with(12)

    def test_the_payload_alone_is_enough(self, tmp_path: Path) -> None:
        code, _, reviewer = _main(tmp_path, env={"GITHUB_REF": ""})
        assert code == 0
        reviewer.find_unreplied_comments.assert_called_once_with(12)

    def test_other_events_still_need_a_pr(self) -> None:
        with (
            patch.object(sys, "argv", ["answerable", "--repo", "o/r"]),
            patch.dict("os.environ", {"GITHUB_EVENT_NAME": "push"}),
            pytest.raises(SystemExit) as exc,
        ):
            cli.main()
        assert exc.value.code == 2
