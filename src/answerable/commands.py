"""Comment commands: ``/answerable review``, ``recheck`` and ``help`` (security rule S8).

A person with push access writes a command as the first line of a comment
on a pull request; the action, run with ``mode: command`` on the
``issue_comment`` event, reads it from the event payload
(``GITHUB_EVENT_PATH``).  No Claude session starts and no checkout is read.

* ``/answerable review`` re-runs the pull request's latest review check
  (``review-check-name``), which then reviews the diff afresh: a re-run
  never carries a verdict forward (:mod:`answerable.carry`).
* ``/answerable recheck`` re-runs its latest replies check
  (``replies-check-name``), so the gate reads the answers as they are now.
* ``/answerable help`` (or ``/answerable`` alone, or a word it does not
  know) posts one comment saying what the commands do.

Before anything is written, the commenter must be a person (not a bot),
not the reviewer identity, and have push access to the repository;
otherwise the command gets a ``confused`` reaction and nothing else, and
the run passes.  An accepted command gets ``eyes`` at once, and ``+1`` once
done (``confused`` when nothing was done).  On a pull request from a fork,
nothing is re-run and the run passes, as the overflow-ack job does:
re-running its jobs would run the fork's code on a maintainer's comment.
The pull request gets one comment saying so (:data:`FORK_NOTE`), posted
only once the commenter passed the checks above; the log and a notice say
it too, and the command gets ``confused``.

A re-run mirrors the overflow-ack job of the replies workflow: the newest
check of that name from GitHub Actions on the head commit; a job can be
re-run only once its whole workflow run has finished, so it waits for that
(at most :data:`WAIT_SECONDS`); a skipped check is not re-run; and when the
pull request's head moved during the wait, nothing is re-run, since the new
head has its own checks.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Protocol

from answerable.events import EventError, read_payload
from answerable.github import CheckRun, GitHubError, JobInfo, PRHead
from answerable.identity import Actor, normalize_actor, same_actor

logger = logging.getLogger(__name__)

# The commands, and the check setting each re-runs.
COMMANDS = ("review", "recheck", "help")
CHECK_SETTINGS = {"review": "review_check_name", "recheck": "replies_check_name"}
# How long a re-run waits for the check's workflow run to finish, and how
# often it looks; the action's job timeout should leave room for the wait.
WAIT_SECONDS = 40 * 60
POLL_SECONDS = 15
# The app whose check runs are GitHub Actions jobs.
ACTIONS_APP = "github-actions"

# "/answerable", then optionally a word, on the first line; anything after
# the word is ignored.
_COMMAND_RE = re.compile(r"/answerable(?:[ \t]+([A-Za-z-]{1,32}))?(?:[ \t].*)?")

HELP_TEXT = """\
**Answerable comment commands**

Write one as the first line of a comment on this pull request. Only people \
with push access can use them.

| Command | What it does |
| --- | --- |
| `/answerable review` | Re-runs the latest review check, which reviews the diff afresh |
| `/answerable recheck` | Re-runs the latest replies check, so it reads the answers as they are now |
| `/answerable help` | Shows this list |

A re-run waits for the check's workflow run to finish first. Pull requests \
from forks are not re-run.
"""

# The note a command on a pull request from a fork gets, in place of what it
# asked for.
FORK_NOTE = """\
**Answerable:** comment commands do not run on pull requests from forks, so \
nothing was done. Re-running a fork's checks on a maintainer's comment would \
run the fork's code.
"""

# What a command run ended as (the run record's command_result).
RESULTS = (
    "ignored", "unauthorized", "fork", "help-posted", "rerun", "no-check",
    "skipped", "head-moved", "timeout", "error",
)


class CommandError(Exception):
    """The event payload is not one a comment command can run from."""


def parse_command(body: object) -> str | None:
    """The command the first line of *body* gives, or ``None`` when it gives none.

    ``/answerable`` alone, or with a word that is not a command, is ``help``.
    """
    if not isinstance(body, str):
        return None
    first = body.lstrip("\ufeff").split("\n", 1)[0].strip()
    match = _COMMAND_RE.fullmatch(first)
    if match is None:
        return None
    word = (match.group(1) or "help").lower()
    return word if word in COMMANDS else "help"


@dataclass(frozen=True)
class CommandEvent:
    """What an ``issue_comment`` event says: the comment, who wrote it, and
    the issue or pull request it is on.  ``commenter`` is ``None`` when who
    wrote it cannot be told."""

    action: str
    number: int
    is_pull_request: bool
    comment_id: int
    body: str
    commenter: Actor | None
    repo: str

    @classmethod
    def from_payload(cls, payload: object) -> CommandEvent:
        """Read an ``issue_comment`` payload; :class:`CommandError` when it is not one."""
        if not isinstance(payload, dict):
            raise CommandError("the event payload is not an object")
        issue = payload.get("issue")
        comment = payload.get("comment")
        if not isinstance(issue, dict) or not isinstance(comment, dict):
            raise CommandError("the event payload has no issue and comment")
        number = issue.get("number")
        ident = comment.get("id")
        for value in (number, ident):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise CommandError("the event payload has no issue number or comment ID")
        assert isinstance(number, int) and isinstance(ident, int)
        user = comment.get("user")
        user = user if isinstance(user, dict) else {}
        action = payload.get("action")
        body = comment.get("body")
        repository = payload.get("repository")
        name = repository.get("full_name") if isinstance(repository, dict) else None
        return cls(
            action=action if isinstance(action, str) else "",
            number=number,
            is_pull_request=isinstance(issue.get("pull_request"), dict),
            comment_id=ident,
            body=body if isinstance(body, str) else "",
            commenter=normalize_actor(user.get("login"), user.get("type")),
            repo=name if isinstance(name, str) else "",
        )


def load_event(path: str | None) -> CommandEvent:
    """The event at *path* (``GITHUB_EVENT_PATH``); :class:`CommandError` when
    it is missing or does not parse."""
    try:
        payload = read_payload(path)
    except EventError as exc:
        raise CommandError(str(exc)) from exc
    return CommandEvent.from_payload(payload)


class CommandHost(Protocol):
    """The GitHub reads and writes a comment command uses
    (:class:`~answerable.github.GitHubClient`)."""

    def get_viewer(self) -> Actor: ...

    def get_push_permission(self, login: str) -> bool: ...

    def get_pr_head(self, pr_number: int) -> PRHead: ...

    def list_check_runs(self, sha: str, name: str) -> list[CheckRun]: ...

    def get_job(self, job_id: int) -> JobInfo: ...

    def get_run_status(self, run_id: int) -> str: ...

    def rerun_job(self, job_id: int) -> None: ...

    def add_reaction(self, comment_id: int, content: str) -> None: ...

    def create_issue_comment(self, number: int, body: str) -> None: ...


@dataclass(frozen=True)
class Outcome:
    """How a command ended: the exit code, the result (one of :data:`RESULTS`),
    and the class name of the error that failed it, if any."""

    code: int
    result: str
    error: str | None = None


def authorize(host: CommandHost, commenter: Actor | None) -> bool:
    """Whether *commenter* may run a command (rule S8): a known person, not
    the reviewer identity, with push access.

    Raises :class:`~answerable.github.GitHubError` when the reviewer identity
    or the permission cannot be read; anything but ``True`` from the
    permission read refuses.
    """
    if commenter is None or commenter.is_bot:
        return False
    reviewer = host.get_viewer()
    if not isinstance(reviewer, Actor):
        raise GitHubError("Could not tell which account the token belongs to")
    if same_actor(commenter, reviewer):
        return False
    return host.get_push_permission(commenter.login) is True


def _react(host: CommandHost, comment_id: int, content: str) -> None:
    """Add a reaction; a failure is only a warning."""
    try:
        host.add_reaction(comment_id, content)
    except Exception:
        logger.warning("Could not add the %s reaction to the command", content, exc_info=True)


def _note(host: CommandHost, number: int, body: str) -> None:
    """Post a note on the pull request; a failure is only a warning."""
    try:
        host.create_issue_comment(number, body)
    except Exception:
        logger.warning("Could not post the note on PR #%d", number, exc_info=True)


def _head(host: CommandHost, number: int) -> PRHead:
    head = host.get_pr_head(number)
    if not isinstance(head, PRHead):
        raise GitHubError(f"Could not read the head commit of PR #{number}")
    return head


def _latest_check(host: CommandHost, sha: str, name: str) -> CheckRun | None:
    runs = host.list_check_runs(sha, name)
    if not isinstance(runs, list):
        raise GitHubError("Could not read the commit's check runs")
    ours = [r for r in runs if isinstance(r, CheckRun) and r.app == ACTIONS_APP]
    return max(ours, key=lambda r: r.id) if ours else None


def _finished(host: CommandHost, check: CheckRun) -> bool:
    """Whether *check* and its whole workflow run have finished."""
    if check.status != "completed":
        return False
    job = host.get_job(check.id)
    if not isinstance(job, JobInfo):
        raise GitHubError(f"Could not read job {check.id}")
    return host.get_run_status(job.run_id) == "completed"


def rerun(
    host: CommandHost, number: int, sha: str, name: str, *,
    sleep: Callable[[float], None] | None = None,
    clock: Callable[[], float] | None = None,
    wait_seconds: float = WAIT_SECONDS,
) -> str:
    """Re-run the latest GitHub Actions check *name* on *sha*, the head of *number*.

    Returns ``rerun``, ``no-check``, ``skipped``, ``head-moved`` or
    ``timeout``; a failed read or re-run raises.  *sleep* and *clock*
    default to :func:`time.sleep` and :func:`time.monotonic`.
    """
    sleep = sleep or time.sleep
    clock = clock or time.monotonic
    deadline = clock() + wait_seconds
    while True:
        check = _latest_check(host, sha, name)
        if check is None:
            logger.info("No %s check on %s from GitHub Actions; nothing to re-run", name, sha)
            return "no-check"
        if _finished(host, check):
            break
        if clock() >= deadline:
            logger.error(
                "The %s check on %s is still running; re-run it by hand once it finishes",
                name, sha,
            )
            return "timeout"
        sleep(POLL_SECONDS)
    if check.conclusion == "skipped":
        logger.info("The %s check on %s was skipped; nothing to re-run", name, sha)
        return "skipped"
    # A push during the wait makes sha stale; the new head has its own checks.
    head = _head(host, number)
    if head.sha != sha:
        logger.info("PR #%d moved from %s to %s; nothing to re-run", number, sha, head.sha)
        return "head-moved"
    host.rerun_job(check.id)
    logger.info("Re-ran the %s check (job %d) on %s", name, check.id, sha)
    return "rerun"


def run_command(
    host: CommandHost,
    event: CommandEvent,
    command: str,
    check_names: Mapping[str, str],
    *,
    sleep: Callable[[float], None] | None = None,
    clock: Callable[[], float] | None = None,
) -> Outcome:
    """Run *command* (:func:`parse_command`) from *event*.

    *check_names* maps ``review`` and ``recheck`` to the check each re-runs.
    Nothing is written before :func:`authorize` accepts the commenter.
    """
    try:
        allowed = authorize(host, event.commenter)
    except Exception as exc:
        logger.error("Could not tell whether the commenter may run commands", exc_info=True)
        _react(host, event.comment_id, "confused")
        return Outcome(1, "error", type(exc).__name__)
    if not allowed:
        logger.info(
            "Not running /answerable %s: the commenter is a bot, the reviewer itself, "
            "or has no push access", command,
        )
        _react(host, event.comment_id, "confused")
        return Outcome(0, "unauthorized")
    _react(host, event.comment_id, "eyes")
    try:
        head = _head(host, event.number)
        if head.cross_repository:
            logger.info("PR #%d is from a fork; comment commands do not run on it", event.number)
            _note(host, event.number, FORK_NOTE)
            _react(host, event.comment_id, "confused")
            return Outcome(0, "fork")
        if command == "help":
            host.create_issue_comment(event.number, HELP_TEXT)
            result = "help-posted"
        else:
            result = rerun(
                host, event.number, head.sha, check_names[command], sleep=sleep, clock=clock,
            )
    except Exception as exc:
        logger.error("The /answerable %s command failed", command, exc_info=True)
        _react(host, event.comment_id, "confused")
        return Outcome(1, "error", type(exc).__name__)
    _react(host, event.comment_id, "+1" if result in ("help-posted", "rerun") else "confused")
    if result == "timeout":
        return Outcome(1, result, "timeout")
    return Outcome(0, result)
