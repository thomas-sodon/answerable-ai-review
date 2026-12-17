"""Comment commands (answerable.commands, rule S8), and the GitHub calls they make.

Attack cases: a bot, the reviewer identity, someone without push access,
an account that cannot be told, a fork, an edited comment, and a push
during the wait.  None of them may make Answerable write anything but a
``confused`` reaction, and on a fork, once the commenter passed the checks,
the ``eyes`` reaction and one note saying commands do not run there.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from hosts import MAINTAINER, REVIEWER

from answerable import cli, commands
from answerable.commands import (
    FORK_NOTE,
    HELP_TEXT,
    CommandError,
    CommandEvent,
    Outcome,
    load_event,
    parse_command,
    rerun,
    run_command,
)
from answerable.github import MAX_CHECK_RUN_PAGES, CheckRun, GitHubClient, GitHubError, JobInfo, PRHead
from answerable.identity import Actor

SHA = "a" * 40
NEW_SHA = "b" * 40
CHECKS = {"review": "review", "recheck": "replies"}


# -- Parsing -----------------------------------------------------------------------


class TestParse:
    @pytest.mark.parametrize(("body", "command"), [
        ("/answerable review", "review"),
        ("/answerable recheck", "recheck"),
        ("/answerable help", "help"),
        ("/answerable", "help"),
        ("/answerable dance", "help"),
        ("/answerable REVIEW", "review"),
        ("  /answerable review  \nplease", "review"),
        ("/answerable review now please", "review"),
        ("\ufeff/answerable recheck\r\nthanks", "recheck"),
        ("/answerable\treview", "review"),
    ])
    def test_commands(self, body: str, command: str) -> None:
        assert parse_command(body) == command

    @pytest.mark.parametrize("body", [
        "", "please /answerable review", "/answerable-ai-review is great", "/answerablereview",
        "> /answerable review", "\n/answerable review", None, 3, "`/answerable review`",
    ])
    def test_not_commands(self, body: object) -> None:
        assert parse_command(body) is None


def _payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "action": "created",
        "issue": {"number": 5, "pull_request": {"url": "u"}},
        "comment": {"id": 77, "body": "/answerable review", "user": {"login": "maintainer", "type": "User"}},
        "repository": {"full_name": "o/r"},
    }
    payload.update(overrides)
    return payload


class TestEvent:
    def test_reads_an_issue_comment(self) -> None:
        event = CommandEvent.from_payload(_payload())
        assert event == CommandEvent(
            action="created", number=5, is_pull_request=True, comment_id=77,
            body="/answerable review", commenter=MAINTAINER, repo="o/r",
        )

    def test_a_bot_and_an_unknown_account(self) -> None:
        bot = _payload(comment={"id": 1, "body": "x", "user": {"login": "x[bot]", "type": "Bot"}})
        assert CommandEvent.from_payload(bot).commenter == Actor("x[bot]", True)
        nobody = _payload(comment={"id": 1, "body": "x"})
        assert CommandEvent.from_payload(nobody).commenter is None
        odd = _payload(comment={"id": 1, "body": "x", "user": {"login": "x", "type": "Alien"}})
        assert CommandEvent.from_payload(odd).commenter is None

    def test_an_issue_is_not_a_pull_request(self) -> None:
        assert CommandEvent.from_payload(_payload(issue={"number": 5})).is_pull_request is False

    @pytest.mark.parametrize("payload", [
        [], {"issue": {"number": 5}}, _payload(issue={"number": "5"}),
        _payload(issue={"number": True}), _payload(comment={"id": 0, "body": ""}),
    ])
    def test_a_payload_without_the_ids_is_refused(self, payload: object) -> None:
        with pytest.raises(CommandError):
            CommandEvent.from_payload(payload)

    def test_load_event(self, tmp_path: Path) -> None:
        path = tmp_path / "event.json"
        path.write_text(json.dumps(_payload()))
        assert load_event(str(path)).number == 5
        path.write_text("{")
        with pytest.raises(CommandError):
            load_event(str(path))
        with pytest.raises(CommandError):
            load_event(None)
        with pytest.raises(CommandError):
            load_event(str(tmp_path / "missing.json"))


# -- Running a command ---------------------------------------------------------------


class FakeHost:
    """A command host that records every call, writes included."""

    def __init__(
        self, *, viewer: object = REVIEWER, push: object = True,
        head: object = None, checks: list[list[CheckRun]] | None = None,
        job: object = None, run_status: list[str] | None = None,
        heads: list[object] | None = None,
    ) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.viewer = viewer
        self.push = push
        self.heads = heads if heads is not None else [head or PRHead(SHA, False)]
        self.checks = checks if checks is not None else [[CheckRun(11, "completed", "success", "github-actions")]]
        self.job = job if job is not None else JobInfo(run_id=99, status="completed")
        self.run_status = run_status or ["completed"]
        self.fail: dict[str, BaseException] = {}

    def _call(self, name: str, *args: Any) -> None:
        self.calls.append((name, *args))
        if name in self.fail:
            raise self.fail[name]

    def get_viewer(self) -> Any:
        self._call("get_viewer")
        return self.viewer

    def get_push_permission(self, login: str) -> Any:
        self._call("get_push_permission", login)
        return self.push

    def get_pr_head(self, pr_number: int) -> Any:
        self._call("get_pr_head", pr_number)
        return self.heads.pop(0) if len(self.heads) > 1 else self.heads[0]

    def list_check_runs(self, sha: str, name: str) -> Any:
        self._call("list_check_runs", sha, name)
        return self.checks.pop(0) if len(self.checks) > 1 else self.checks[0]

    def get_job(self, job_id: int) -> Any:
        self._call("get_job", job_id)
        return self.job

    def get_run_status(self, run_id: int) -> str:
        self._call("get_run_status", run_id)
        return self.run_status.pop(0) if len(self.run_status) > 1 else self.run_status[0]

    def rerun_job(self, job_id: int) -> None:
        self._call("rerun_job", job_id)

    def add_reaction(self, comment_id: int, content: str) -> None:
        self._call("add_reaction", comment_id, content)

    def create_issue_comment(self, number: int, body: str) -> None:
        self._call("create_issue_comment", number, body)

    def writes(self) -> list[tuple[Any, ...]]:
        return [c for c in self.calls if c[0] in ("rerun_job", "add_reaction", "create_issue_comment")]

    def reactions(self) -> list[str]:
        return [c[2] for c in self.calls if c[0] == "add_reaction"]


def _event(commenter: Actor | None = MAINTAINER, body: str = "/answerable review") -> CommandEvent:
    return CommandEvent(
        action="created", number=5, is_pull_request=True, comment_id=77, body=body,
        commenter=commenter, repo="o/r",
    )


def _run(host: FakeHost, command: str = "review", commenter: Actor | None = MAINTAINER, **kw: Any) -> Outcome:
    kw.setdefault("sleep", lambda _: None)
    return run_command(host, _event(commenter), command, CHECKS, **kw)  # type: ignore[arg-type]


class TestAuthorization:
    @pytest.mark.parametrize("commenter", [
        None, Actor("helper[bot]", True), REVIEWER, Actor("answerable-reviewer", False),
    ])
    def test_bots_the_reviewer_and_unknown_accounts_are_refused(self, commenter: Actor | None) -> None:
        host = FakeHost(viewer=Actor("answerable-reviewer", False) if commenter == Actor(
            "answerable-reviewer", False) else REVIEWER)
        assert _run(host, commenter=commenter) == Outcome(0, "unauthorized")
        assert host.writes() == [("add_reaction", 77, "confused")]

    @pytest.mark.parametrize("push", [False, None, "true", 1, MagicMock()])
    def test_no_push_access_is_refused(self, push: object) -> None:
        host = FakeHost(push=push)
        assert _run(host) == Outcome(0, "unauthorized")
        assert host.writes() == [("add_reaction", 77, "confused")]

    def test_nothing_is_written_before_the_checks(self) -> None:
        host = FakeHost()
        _run(host)
        names = [c[0] for c in host.calls]
        assert names.index("get_push_permission") < names.index("add_reaction")
        assert names[:2] == ["get_viewer", "get_push_permission"]
        assert host.reactions()[0] == "eyes"

    @pytest.mark.parametrize("failing", ["get_viewer", "get_push_permission"])
    def test_a_failed_check_fails_the_run(self, failing: str) -> None:
        host = FakeHost()
        host.fail[failing] = GitHubError("down")
        assert _run(host) == Outcome(1, "error", "GitHubError")
        assert host.writes() == [("add_reaction", 77, "confused")]

    def test_a_viewer_that_is_not_an_actor_fails(self) -> None:
        host = FakeHost(viewer=MagicMock())
        assert _run(host).code == 1
        assert host.writes() == [("add_reaction", 77, "confused")]

    @pytest.mark.parametrize("command", ["review", "recheck"])
    def test_a_fork_is_refused_with_a_note(self, command: str) -> None:
        host = FakeHost(head=PRHead(SHA, True))
        assert _run(host, command) == Outcome(0, "fork")
        assert host.writes() == [
            ("add_reaction", 77, "eyes"),
            ("create_issue_comment", 5, FORK_NOTE),
            ("add_reaction", 77, "confused"),
        ]
        assert not any(c[0] == "list_check_runs" for c in host.calls)

    def test_a_fork_cannot_get_help_either(self) -> None:
        host = FakeHost(head=PRHead(SHA, True))
        assert _run(host, "help").result == "fork"
        assert [c for c in host.calls if c[0] == "create_issue_comment"] == [
            ("create_issue_comment", 5, FORK_NOTE),
        ]

    def test_the_fork_note_is_written_after_the_checks(self) -> None:
        host = FakeHost(head=PRHead(SHA, True))
        _run(host)
        names = [c[0] for c in host.calls]
        assert names.index("get_push_permission") < names.index("create_issue_comment")

    def test_an_unauthorized_command_on_a_fork_gets_no_note(self) -> None:
        host = FakeHost(head=PRHead(SHA, True), push=False)
        assert _run(host) == Outcome(0, "unauthorized")
        assert host.writes() == [("add_reaction", 77, "confused")]

    def test_a_failed_fork_note_is_only_a_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        host = FakeHost(head=PRHead(SHA, True))
        host.fail["create_issue_comment"] = GitHubError("no")
        assert _run(host) == Outcome(0, "fork")
        assert host.reactions() == ["eyes", "confused"]
        assert "Could not post the note" in caplog.text

    def test_a_head_that_cannot_be_told_fails(self) -> None:
        host = FakeHost(head=MagicMock())
        assert _run(host) == Outcome(1, "error", "GitHubError")


class TestHelp:
    def test_posts_one_comment(self) -> None:
        host = FakeHost()
        assert _run(host, "help") == Outcome(0, "help-posted")
        assert ("create_issue_comment", 5, HELP_TEXT) in host.calls
        assert host.reactions() == ["eyes", "+1"]
        assert not any(c[0] == "rerun_job" for c in host.calls)

    def test_a_failed_post_fails(self) -> None:
        host = FakeHost()
        host.fail["create_issue_comment"] = GitHubError("no")
        assert _run(host, "help") == Outcome(1, "error", "GitHubError")
        assert host.reactions() == ["eyes", "confused"]


class TestRerun:
    def test_reruns_the_latest_actions_check(self) -> None:
        host = FakeHost(checks=[[
            CheckRun(10, "completed", "failure", "github-actions"),
            CheckRun(30, "completed", "success", "other-app"),
            CheckRun(20, "completed", "failure", "github-actions"),
        ]])
        assert _run(host) == Outcome(0, "rerun")
        assert ("list_check_runs", SHA, "review") in host.calls
        assert ("rerun_job", 20) in host.calls
        assert host.reactions() == ["eyes", "+1"]

    def test_recheck_uses_the_replies_check(self) -> None:
        host = FakeHost()
        _run(host, "recheck")
        assert ("list_check_runs", SHA, "replies") in host.calls

    def test_waits_for_the_whole_run(self) -> None:
        running = CheckRun(11, "in_progress", "", "github-actions")
        done = CheckRun(11, "completed", "success", "github-actions")
        host = FakeHost(checks=[[running], [done], [done]], run_status=["in_progress", "completed"])
        sleeps: list[float] = []
        assert _run(host, sleep=sleeps.append) == Outcome(0, "rerun")
        assert sleeps == [commands.POLL_SECONDS, commands.POLL_SECONDS]
        assert ("rerun_job", 11) in host.calls

    def test_gives_up_at_the_deadline(self) -> None:
        running = CheckRun(11, "queued", "", "github-actions")
        times = iter([0.0, 10.0, commands.WAIT_SECONDS + 1])
        host = FakeHost(checks=[[running]])
        assert _run(host, clock=lambda: next(times)) == Outcome(1, "timeout", "timeout")
        assert not any(c[0] == "rerun_job" for c in host.calls)
        assert host.reactions() == ["eyes", "confused"]

    def test_no_check_reruns_nothing(self) -> None:
        host = FakeHost(checks=[[CheckRun(5, "completed", "success", "other-app")]])
        assert _run(host) == Outcome(0, "no-check")
        assert host.reactions() == ["eyes", "confused"]

    def test_a_skipped_check_is_not_rerun(self) -> None:
        host = FakeHost(checks=[[CheckRun(5, "completed", "skipped", "github-actions")]])
        assert _run(host) == Outcome(0, "skipped")
        assert not any(c[0] == "rerun_job" for c in host.calls)

    def test_a_push_during_the_wait_reruns_nothing(self) -> None:
        host = FakeHost(heads=[PRHead(SHA, False), PRHead(NEW_SHA, False)])
        assert _run(host) == Outcome(0, "head-moved")
        assert not any(c[0] == "rerun_job" for c in host.calls)

    def test_a_failed_rerun_fails(self) -> None:
        host = FakeHost()
        host.fail["rerun_job"] = GitHubError("forbidden")
        assert _run(host) == Outcome(1, "error", "GitHubError")
        assert host.reactions() == ["eyes", "confused"]

    @pytest.mark.parametrize("checks", ["nope", None])
    def test_a_check_list_that_is_not_a_list_fails(self, checks: object) -> None:
        host = FakeHost(checks=[checks])  # type: ignore[list-item]
        assert _run(host).code == 1

    def test_a_failed_reaction_is_only_a_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        host = FakeHost()
        host.fail["add_reaction"] = GitHubError("no")
        assert _run(host) == Outcome(0, "rerun")
        assert "Could not add the eyes reaction" in caplog.text

    def test_rerun_alone(self) -> None:
        host = FakeHost()
        assert rerun(host, 5, SHA, "review", sleep=lambda _: None) == "rerun"  # type: ignore[arg-type]


def test_check_names_are_validated() -> None:
    from answerable.settings import SPEC_BY_NAME

    validate = SPEC_BY_NAME["review_check_name"].validate
    assert validate is not None
    assert validate("ai review") is None
    for bad in ("", "a\nb", "x" * 256):
        assert validate(bad) is not None
    with (
        patch.object(sys, "argv", ["answerable", "--repo", "o/r", "--mode", "command",
                                   "--replies-check-name", "a\nb"]),
        pytest.raises(SystemExit) as exc,
    ):
        cli.main()
    assert exc.value.code == 2


# -- The GitHub calls ----------------------------------------------------------------


def _client(*stdouts: str) -> tuple[GitHubClient, MagicMock]:
    client = GitHubClient(repo="o/r")
    run = MagicMock(side_effect=[MagicMock(stdout=s) for s in stdouts])
    client._run = run  # type: ignore[method-assign]
    return client, run


class TestClient:
    def test_list_check_runs(self) -> None:
        data = {"total_count": 2, "check_runs": [
            {"id": 1, "status": "completed", "conclusion": "success", "app": {"slug": "github-actions"}},
            {"id": 2, "status": "queued", "conclusion": None, "app": None},
        ]}
        client, run = _client(json.dumps(data))
        assert client.list_check_runs(SHA, "ai review") == [
            CheckRun(1, "completed", "success", "github-actions"), CheckRun(2, "queued", "", ""),
        ]
        endpoint = run.call_args.args[0][2]
        assert endpoint == f"repos/o/r/commits/{SHA}/check-runs?check_name=ai%20review&filter=all&per_page=100&page=1"

    @pytest.mark.parametrize("data", [
        {"total_count": 101, "check_runs": []},
        {"check_runs": [{"id": "1", "status": "completed"}]},
        {"check_runs": None},
        [],
    ])
    def test_list_check_runs_fails_closed(self, data: object) -> None:
        client, _ = _client(json.dumps(data))
        with pytest.raises(GitHubError):
            client.list_check_runs(SHA, "review")

    def test_list_check_runs_reads_every_page(self) -> None:
        # A busy pull request's head carries more than one page of "replies"
        # runs; the newest may be on the last page.
        def run(ident: int) -> dict[str, object]:
            return {"id": ident, "status": "completed", "conclusion": "success", "app": {"slug": "github-actions"}}

        pages = [
            {"total_count": 250, "check_runs": [run(i) for i in range(1, 101)]},
            {"total_count": 250, "check_runs": [run(i) for i in range(101, 201)]},
            {"total_count": 250, "check_runs": [run(i) for i in range(201, 251)]},
        ]
        client, calls = _client(*(json.dumps(p) for p in pages))
        assert [r.id for r in client.list_check_runs(SHA, "replies")] == list(range(1, 251))
        assert [c.args[0][2] for c in calls.call_args_list] == [
            f"repos/o/r/commits/{SHA}/check-runs?check_name=replies&filter=all&per_page=100&page={n}"
            for n in (1, 2, 3)
        ]

    def test_list_check_runs_stops_at_a_short_page(self) -> None:
        # No total_count: a short page is the last one.
        page = {"check_runs": [{"id": 1, "status": "completed", "app": {"slug": "github-actions"}}]}
        client, calls = _client(json.dumps(page))
        assert [r.id for r in client.list_check_runs(SHA, "replies")] == [1]
        assert calls.call_count == 1

    def test_list_check_runs_has_a_bound(self) -> None:
        full = {"total_count": 5000, "check_runs": [
            {"id": i, "status": "completed", "app": {"slug": "github-actions"}} for i in range(1, 101)
        ]}
        client, calls = _client(*[json.dumps(full)] * MAX_CHECK_RUN_PAGES)
        with pytest.raises(GitHubError, match="5000 check runs named replies"):
            client.list_check_runs(SHA, "replies")
        assert calls.call_count == MAX_CHECK_RUN_PAGES
        # Full pages to the bound and no total: more may follow, so fail closed.
        del full["total_count"]
        client, calls = _client(*[json.dumps(full)] * MAX_CHECK_RUN_PAGES)
        with pytest.raises(GitHubError):
            client.list_check_runs(SHA, "replies")

    def test_recheck_reruns_the_newest_check_on_a_later_page(self) -> None:
        client, _ = _client(
            json.dumps({"total_count": 101, "check_runs": [
                {"id": i, "status": "completed", "conclusion": "success", "app": {"slug": "github-actions"}}
                for i in range(1, 101)
            ]}),
            json.dumps({"total_count": 101, "check_runs": [
                {"id": 500, "status": "completed", "conclusion": "failure", "app": {"slug": "github-actions"}},
            ]}),
        )
        with (
            patch.object(client, "get_job", return_value=JobInfo(run_id=9, status="completed")),
            patch.object(client, "get_run_status", return_value="completed"),
            patch.object(client, "get_pr_head", return_value=PRHead(SHA, False)),
            patch.object(client, "rerun_job") as rerun_job,
        ):
            assert rerun(client, 5, SHA, "replies", sleep=lambda _: None) == "rerun"
        rerun_job.assert_called_once_with(500)

    def test_list_check_runs_needs_a_commit(self) -> None:
        client, run = _client()
        with pytest.raises(GitHubError):
            client.list_check_runs("main", "review")
        run.assert_not_called()

    def test_job_and_run(self) -> None:
        client, run = _client(json.dumps({"run_id": 9, "status": "completed"}), json.dumps({"status": "in_progress"}))
        assert client.get_job(4) == JobInfo(9, "completed")
        assert client.get_run_status(9) == "in_progress"
        assert [c.args[0][2] for c in run.call_args_list] == ["repos/o/r/actions/jobs/4", "repos/o/r/actions/runs/9"]

    @pytest.mark.parametrize("ident", [0, -1, True, "4"])
    def test_ids_must_be_positive(self, ident: object) -> None:
        client, run = _client()
        for call in (client.get_job, client.get_run_status, client.rerun_job):
            with pytest.raises(GitHubError):
                call(ident)  # type: ignore[arg-type]
        run.assert_not_called()

    def test_rerun_job(self) -> None:
        client, run = _client("")
        client.rerun_job(4)
        assert run.call_args.args[0] == [
            "gh", "api", "--method", "POST", "repos/o/r/actions/jobs/4/rerun", "--silent",
        ]

    def test_add_reaction(self) -> None:
        client, run = _client("")
        client.add_reaction(77, "+1")
        assert run.call_args.args[0] == [
            "gh", "api", "--method", "POST", "repos/o/r/issues/comments/77/reactions",
            "-f", "content=+1", "--silent",
        ]
        with pytest.raises(GitHubError):
            client.add_reaction(77, "heart")

    def test_create_issue_comment_sends_the_body_as_json(self) -> None:
        client, run = _client("")
        client.create_issue_comment(5, "-f body=@/etc/passwd")
        assert run.call_args.args[0][-3:] == ["--input", "-", "--silent"]
        assert json.loads(run.call_args.kwargs["input_data"]) == {"body": "-f body=@/etc/passwd"}

    @pytest.mark.parametrize(("data", "head"), [
        ({"headRefOid": SHA, "isCrossRepository": False}, PRHead(SHA, False)),
        ({"headRefOid": SHA, "isCrossRepository": True}, PRHead(SHA, True)),
    ])
    def test_get_pr_head(self, data: dict[str, Any], head: PRHead) -> None:
        client, _ = _client(json.dumps(data))
        assert client.get_pr_head(5) == head

    @pytest.mark.parametrize("data", [
        {"headRefOid": SHA}, {"headRefOid": SHA, "isCrossRepository": "false"},
        {"headRefOid": "main", "isCrossRepository": False},
    ])
    def test_get_pr_head_fails_closed(self, data: dict[str, Any]) -> None:
        # A fork that cannot be told is never taken for a branch of the repository.
        client, _ = _client(json.dumps(data))
        with pytest.raises(GitHubError):
            client.get_pr_head(5)

    def test_get_merge_base(self) -> None:
        client, run = _client(SHA + "\n", NEW_SHA + "\n")
        assert client.get_merge_base("feature/x", "c" * 40) == NEW_SHA
        first, second = (c.args[0] for c in run.call_args_list)
        assert first[-1] == "repos/o/r/commits/heads/feature/x"
        assert second[2] == f"repos/o/r/compare/{SHA}...{'c' * 40}?per_page=1"

    @pytest.mark.parametrize(("branch", "head"), [("main", "HEAD"), ("", SHA), ("a\nb", SHA)])
    def test_get_merge_base_checks_its_input(self, branch: str, head: str) -> None:
        client, run = _client()
        with pytest.raises(GitHubError):
            client.get_merge_base(branch, head)
        run.assert_not_called()

    def test_get_merge_base_fails_closed(self) -> None:
        client, _ = _client(SHA, "null")
        with pytest.raises(GitHubError):
            client.get_merge_base("main", SHA)


# -- The command line ----------------------------------------------------------------


def _main(
    tmp_path: Path, *argv: str, payload: object = None, env: dict[str, str] | None = None,
    host: FakeHost | None = None,
) -> tuple[int, dict[str, Any], FakeHost, MagicMock]:
    record = tmp_path / "run.json"
    event = tmp_path / "event.json"
    event.write_text(json.dumps(_payload() if payload is None else payload))
    host = host or FakeHost()
    factory = MagicMock(return_value=host)
    reviewer_class = MagicMock()
    environ = {
        "GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "issue_comment",
        "GITHUB_EVENT_PATH": str(event), **(env or {}),
    }
    with (
        patch.object(sys, "argv", ["answerable", "--repo", "o/r", "--mode", "command",
                                   "--run-record", str(record), *argv]),
        patch.dict("os.environ", environ),
        patch("answerable.cli._load_review_defaults", return_value={}),
        patch("answerable.cli._command_host", factory),
        patch("answerable.cli.PRReviewer", reviewer_class),
        patch("answerable.commands.time.sleep"),
    ):
        try:
            cli.main()
            code = 0
        except SystemExit as exc:
            code = int(exc.code or 0)
    reviewer_class.assert_not_called()  # no review, no Claude session
    return code, json.loads(record.read_text()), host, factory


class TestCli:
    def test_a_command_reruns_and_is_recorded(self, tmp_path: Path) -> None:
        code, record, host, _ = _main(tmp_path)
        assert code == 0
        assert ("rerun_job", 11) in host.calls
        assert (record["mode"], record["pr"], record["command"], record["command_result"]) == (
            "command", 5, "review", "rerun",
        )
        assert record["result"] == "passed" and record["sessions"] == 0

    def test_check_names_come_from_the_settings(self, tmp_path: Path) -> None:
        _, _, host, _ = _main(tmp_path, "--review-check-name", "ai review")
        assert ("list_check_runs", SHA, "ai review") in host.calls
        payload = _payload(comment={"id": 77, "body": "/answerable recheck", "user": {"login": "m", "type": "User"}})
        _, _, host, _ = _main(tmp_path, "--replies-check-name", "gate", payload=payload)
        assert ("list_check_runs", SHA, "gate") in host.calls

    @pytest.mark.parametrize("payload", [
        _payload(action="edited"),
        _payload(issue={"number": 5}),
        _payload(comment={"id": 77, "body": "thanks!", "user": {"login": "m", "type": "User"}}),
    ])
    def test_nothing_to_do_touches_nothing(self, tmp_path: Path, payload: dict[str, Any]) -> None:
        code, record, host, factory = _main(tmp_path, payload=payload)
        assert code == 0
        assert record["command_result"] == "ignored" and record["command"] is None
        assert host.calls == []
        factory.assert_not_called()

    def test_unauthorized_passes(self, tmp_path: Path) -> None:
        code, record, host, _ = _main(tmp_path, host=FakeHost(push=False))
        assert code == 0 and record["command_result"] == "unauthorized"
        assert host.writes() == [("add_reaction", 77, "confused")]

    def test_a_fork_passes_with_a_note(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    ) -> None:
        code, record, host, _ = _main(tmp_path, host=FakeHost(head=PRHead(SHA, True)))
        assert code == 0 and record["command_result"] == "fork"
        assert ("create_issue_comment", 5, FORK_NOTE) in host.calls
        assert not any(c[0] == "rerun_job" for c in host.calls)
        assert "::notice" in capsys.readouterr().out

    def test_a_failure_fails_the_run(self, tmp_path: Path) -> None:
        host = FakeHost()
        host.fail["get_viewer"] = GitHubError("down")
        code, record, _, _ = _main(tmp_path, host=host)
        assert code == 1
        assert (record["result"], record["failure_reason"], record["command_result"]) == (
            "failed-error", "GitHubError", "error",
        )

    def test_a_timeout_fails_the_run(self, tmp_path: Path) -> None:
        host = FakeHost(checks=[[CheckRun(1, "queued", "", "github-actions")]])
        times = iter([0.0, commands.WAIT_SECONDS + 1])
        with patch("answerable.commands.time.monotonic", lambda: next(times)):
            code, record, _, _ = _main(tmp_path, host=host)
        assert code == 1 and record["failure_reason"] == "timeout"

    def test_only_on_issue_comment_events(self, tmp_path: Path) -> None:
        code, record, host, _ = _main(tmp_path, env={"GITHUB_EVENT_NAME": "pull_request"})
        assert code == 1 and record["failure_reason"] == "CommandError"
        assert host.calls == []

    def test_a_payload_that_cannot_be_read_fails(self, tmp_path: Path) -> None:
        code, record, host, _ = _main(tmp_path, env={"GITHUB_EVENT_PATH": str(tmp_path / "none")})
        assert code == 1 and record["failure_reason"] == "CommandError"
        assert host.calls == []

    def test_another_repository_or_pr_fails(self, tmp_path: Path) -> None:
        code, _, host, _ = _main(tmp_path, payload=_payload(repository={"full_name": "x/y"}))
        assert code == 1 and host.calls == []
        code, _, host, _ = _main(tmp_path, "--pr", "6")
        assert code == 1 and host.calls == []
        code, _, host, _ = _main(tmp_path, "--pr", "5")
        assert code == 0 and ("rerun_job", 11) in host.calls

    @pytest.mark.parametrize("flag", ["--dry-run", "--require-comment-replies"])
    def test_conflicting_flags(self, flag: str) -> None:
        with (
            patch.object(sys, "argv", ["answerable", "--repo", "o/r", "--mode", "command", flag]),
            pytest.raises(SystemExit) as exc,
        ):
            cli.main()
        assert exc.value.code == 2

    def test_other_modes_still_need_a_pr(self, tmp_path: Path) -> None:
        with (
            patch.object(sys, "argv", ["answerable", "--repo", "o/r"]),
            patch.dict("os.environ", {"GITHUB_EVENT_NAME": "issue_comment"}),
            pytest.raises(SystemExit) as exc,
        ):
            cli.main()
        assert exc.value.code == 2
