"""GitHub client for code review operations.

Wraps the ``gh`` CLI for PR review interactions: fetching diffs, posting
inline review comments, managing review threads, and listing issues.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import re
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote

from answerable.identity import (
    Actor,
    Authorship,
    actor_of,
    authorship_of,
    normalize_actor,
    user_actor_of,
)
from answerable.provider import gh_env
from answerable.settings import validate_repo_path

logger = logging.getLogger("answerable")


class GitHubError(Exception):
    """Raised when a GitHub CLI operation fails.

    ``status`` is the HTTP status gh reported (``gh: Not Found (HTTP 404)``),
    or ``None`` when there was none, as for a timeout.
    """

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


_HTTP_STATUS_RE = re.compile(r"\(HTTP (\d{3})\)")
_COMMAND_LINE_PREFIX = "gh command failed"
# How gh pr diff reports GitHub refusing a diff as too large (300 files or
# 20,000 lines): "could not find pull request diff: HTTP 406: Sorry, ...".
_DIFF_TOO_LARGE_RE = re.compile(r"\bHTTP 406\b")


class FileContentError(GitHubError):
    """A file :meth:`GitHubClient.get_file_text` reached is not usable text.

    ``reason`` says why in fixed words: ``not a file`` (a directory, symlink
    or submodule), ``too large``, ``not base64`` or ``not UTF-8 text``.  Any
    other failure of the read is a plain :class:`GitHubError`.
    """

    def __init__(self, message: str, *, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


class DiffTooLargeError(GitHubError):
    """GitHub refused to serve a pull request's diff as too large (HTTP 406)."""


def diff_too_large(exc: BaseException) -> bool:
    """Whether *exc* is GitHub refusing a diff as too large."""
    return isinstance(exc, DiffTooLargeError) or (
        isinstance(exc, GitHubError) and exc.status == 406
    )


def refusal_detail(exc: GitHubError) -> str | None:
    """What GitHub said when it refused a request as invalid (HTTP 422).

    ``None`` for any other failure.  The command line that starts the
    message of a failed gh call is left out, so only GitHub's answer is read.
    """
    if exc.status != 422:
        return None
    lines = str(exc).splitlines()
    if lines and lines[0].startswith(_COMMAND_LINE_PREFIX):
        lines = lines[1:]
    return "\n".join(lines)
# A commit ID: SHA-1 (40 hex digits) or SHA-256 (64).
_COMMIT_SHA_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


@dataclass(frozen=True)
class BranchHead:
    """A branch and the commit it pointed at when read."""

    name: str
    sha: str


@dataclass(frozen=True)
class PRMeta:
    """A pull request's metadata, from one ``gh pr view`` call.

    Text fields are as GitHub returns them (``""`` when absent).
    ``author_login`` is gh's login, which for an app is ``app/<slug>``.
    """

    title: str = ""
    body: str = ""
    is_draft: bool = False
    labels: tuple[str, ...] = field(default_factory=tuple)
    author_login: str = ""
    author_is_bot: bool = False
    base_ref: str = ""
    head_sha: str = ""
    head_ref: str = ""
    is_cross_repository: bool = False

    @property
    def author(self) -> Actor | None:
        """The PR's author as an :class:`~answerable.identity.Actor`; ``None`` if unknown."""
        return normalize_actor(self.author_login, self.author_is_bot)


@dataclass(frozen=True)
class ReviewRecord:
    """A submitted review of a PR, with who wrote and last edited it.

    ``comment_count`` is how many inline comments the review holds now
    (``None`` when GitHub did not say); ``commit`` is the commit it was
    posted on and ``submitted_at`` when (GraphQL ``submittedAt``), each
    ``""`` when unknown.
    """

    body: str
    by: Authorship
    commit: str = ""
    comment_count: int | None = None
    state: str = ""
    database_id: int = 0
    submitted_at: str = ""


@dataclass(frozen=True)
class CommentRecord:
    """A PR conversation (issue) comment, with who wrote and last edited it."""

    body: str
    by: Authorship
    database_id: int = 0


@dataclass(frozen=True)
class PRFile:
    """One changed file from ``pulls/{n}/files``.

    ``patch`` is the file's hunks, or ``None`` when GitHub gave none (a binary
    file, or one too large); ``changes`` counts its added and removed lines.
    """

    path: str
    status: str = "modified"
    previous_path: str = ""
    patch: str | None = None
    changes: int = 0


@dataclass(frozen=True)
class PRFileList:
    """The changed files GitHub lists, and how many the pull request has (``None``: unknown)."""

    files: tuple[PRFile, ...] = ()
    total: int | None = None


@dataclass(frozen=True)
class CommitRecord:
    """A pull request commit's author and committer, as GitHub links them to
    accounts (``None``: no account), and whether its signature is verified."""

    sha: str
    author: Actor | None
    committer: Actor | None
    verified: bool = False


@dataclass(frozen=True)
class IssueRecord:
    """An open issue, with who wrote it and who set its current title.

    ``title_by`` is the account that last renamed it, or its author when
    nobody did; ``None`` when that is not known.
    """

    number: int
    title: str
    body: str
    labels: tuple[str, ...]
    by: Authorship
    title_by: Actor | None


@dataclass(frozen=True)
class IssueRef:
    """An issue a pull request says it closes: its number and its repository
    (``owner/name`` as GitHub gives it)."""

    number: int
    repo: str


@dataclass(frozen=True)
class IssueText:
    """An issue's title and body, as its author wrote them (``""`` when absent)."""

    number: int
    title: str
    body: str


@dataclass(frozen=True)
class CheckRun:
    """One check run on a commit: its ID (for GitHub Actions, the job's ID),
    ``status`` (``queued``, ``in_progress``, ``completed`` ...), ``conclusion``
    (``""`` until it completes) and the slug of the app that created it."""

    id: int
    status: str
    conclusion: str
    app: str


@dataclass(frozen=True)
class JobInfo:
    """A GitHub Actions job: the workflow run it belongs to, and its status."""

    run_id: int
    status: str


@dataclass(frozen=True)
class PRHead:
    """A pull request's head commit, and whether it comes from another
    repository (a fork)."""

    sha: str
    cross_repository: bool


# The reactions Answerable adds to a comment command.
REACTIONS = frozenset({"eyes", "+1", "confused"})


# Most issues a pull request closes that are read (GitHub's own list).
MAX_CLOSING_ISSUES = 25


# Most pages (of up to 100 items) one paginated read follows.  A read that
# would need more fails closed (GitHubError) rather than act on part of the data.
MAX_PAGES = 50
# Most pages of open issues read.  Fewer issues only means fewer findings
# count as tracked, so the read stops there instead of failing.
MAX_ISSUE_PAGES = 10
# GitHub lists at most 3,000 files of a pull request, and 250 of its commits.
MAX_LISTED_FILES = 3000
MAX_LISTED_COMMITS = 250
_REST_PAGE = 100
# Pages of check runs of one name read for a commit (100 runs each).
MAX_CHECK_RUN_PAGES = 10

_ACTOR = "{__typename login}"
_EDIT_FIELDS = f"author{_ACTOR} lastEditedAt editor{_ACTOR}"
_PAGE_INFO = "pageInfo{hasNextPage endCursor}"
_THREAD_COMMENTS = (
    f"{_PAGE_INFO} nodes{{databaseId path body line originalLine "
    "author{__typename login}}"
)
_REVIEWS_QUERY = (
    "query($owner:String!,$repo:String!,$pr:Int!,$after:String){"
    "repository(owner:$owner,name:$repo){pullRequest(number:$pr){"
    f"reviews(first:100,after:$after){{{_PAGE_INFO} nodes{{"
    f"databaseId body state submittedAt {_EDIT_FIELDS} commit{{oid}} comments{{totalCount}}"
    "}}}}}"
)
_ISSUE_COMMENTS_QUERY = (
    "query($owner:String!,$repo:String!,$pr:Int!,$after:String){"
    "repository(owner:$owner,name:$repo){pullRequest(number:$pr){"
    f"comments(first:100,after:$after){{{_PAGE_INFO} nodes{{databaseId body {_EDIT_FIELDS}}}}}"
    "}}}"
)
_OPEN_ISSUES_QUERY = (
    "query($owner:String!,$repo:String!,$after:String){"
    "repository(owner:$owner,name:$repo){"
    "issues(states:OPEN,first:100,after:$after,orderBy:{field:CREATED_AT,direction:DESC}){"
    f"{_PAGE_INFO} nodes{{number title body {_EDIT_FIELDS} labels(first:50){{nodes{{name}}}} "
    f"timelineItems(itemTypes:[RENAMED_TITLE_EVENT],last:1){{nodes{{... on RenamedTitleEvent{{actor{_ACTOR}}}}}}}"
    "}}}}"
)
# A label Python names in a query: plain text, never a value from a comment.
_LABEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._:/-]{0,49}")
_CLOSING_ISSUES_QUERY = (
    "query($owner:String!,$repo:String!,$pr:Int!){"
    "repository(owner:$owner,name:$repo){pullRequest(number:$pr){"
    f"closingIssuesReferences(first:{MAX_CLOSING_ISSUES}){{nodes{{number repository{{nameWithOwner}}}}}}"
    "}}}"
)
_OPEN_PRS_QUERY = (
    "query($owner:String!,$repo:String!,$after:String){"
    "repository(owner:$owner,name:$repo){"
    f"pullRequests(states:OPEN,first:100,after:$after){{{_PAGE_INFO} nodes{{number headRefOid}}}}"
    "}}"
)
# A person's login, as the permission endpoint takes it.  An Enterprise
# Managed User's is IDP-USERNAME_SHORTCODE, so it holds an underscore, and
# may run past 39 characters.
_USER_LOGIN_RE = re.compile(r"[a-z0-9](?:[a-z0-9_-]{0,98}[a-z0-9])?")


def _read_page(connection: Any) -> tuple[list[dict[str, Any]], str | None]:
    """Return a GraphQL connection's nodes and the cursor of its next page.

    The cursor is ``None`` on the last page.  Raises :class:`KeyError` or
    :class:`TypeError` for anything that leaves the page incomplete: no node
    list, a null node, no ``pageInfo``, or a next page without a cursor.
    """
    nodes = connection["nodes"]
    if not isinstance(nodes, list) or not all(isinstance(n, dict) for n in nodes):
        raise TypeError("the node list is missing or has gaps")
    info = connection["pageInfo"]
    if info["hasNextPage"] is False:
        return nodes, None
    cursor = info["endCursor"]
    if info["hasNextPage"] is not True or not isinstance(cursor, str) or not cursor:
        raise TypeError("the next page can't be found")
    return nodes, cursor


def _int_or_zero(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _positive(value: object) -> int:
    """*value* when it is a positive integer, for a REST path; else :class:`GitHubError`."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise GitHubError("Not a positive ID")
    return value


def _branch_name_ok(name: object) -> bool:
    """Whether *name* can be a branch name: text without control characters, up to 255."""
    return (
        isinstance(name, str) and 0 < len(name) <= 255
        and not any(ord(ch) < 32 or ord(ch) == 127 for ch in name)
    )


def _rest_actor(user: object) -> Actor | None:
    """The :class:`Actor` of a REST ``user`` object (``login`` and ``type``)."""
    if not isinstance(user, dict):
        return None
    return normalize_actor(user.get("login"), user.get("type"))


# GitHub refuses ``resolveReviewThread`` and ``unresolveReviewThread`` with
# this FORBIDDEN error to a token that has ``pull-requests: write`` but only
# ``contents: read``.
_THREAD_PERMISSION_HINT = (
    "; GitHub refused it as FORBIDDEN, so the token is missing a permission: "
    "resolving or unresolving a review thread needs contents: write as well as "
    "pull-requests: write"
)


def _thread_permission_hint(text: str) -> str:
    """Return :data:`_THREAD_PERMISSION_HINT` if *text* is GitHub's refusal of
    a thread mutation for lack of permission, else ``""``."""
    if "Resource not accessible by integration" in text or '"FORBIDDEN"' in text:
        return _THREAD_PERMISSION_HINT
    return ""


class CodeHost(Protocol):
    """Protocol for GitHub review operations — allows test doubles."""

    def get_pr_diff(self, pr_number: int) -> str: ...

    def get_pr_head_sha(self, pr_number: int) -> str: ...

    def get_pr_info(self, pr_number: int) -> dict[str, str]: ...

    def post_pr_review(
        self, pr_number: int, payload: dict[str, Any],
    ) -> None: ...

    def get_pr_review_threads(
        self, pr_number: int,
    ) -> list[dict[str, Any]]: ...

    def get_pr_review_bodies(self, pr_number: int) -> list[str]: ...

    def get_pr_comment_bodies(self, pr_number: int) -> list[str]: ...

    def get_pr_comments(self, pr_number: int) -> list[dict[str, Any]]: ...

    def get_permission(self, login: str) -> str: ...

    def check_connectivity(self, pr_number: int) -> None: ...

    def reply_to_review_comment(
        self, pr_number: int, comment_id: int, body: str,
    ) -> bool | None: ...

    def unresolve_review_thread(self, thread_id: str) -> bool: ...

    def resolve_review_thread(self, thread_id: str) -> bool: ...

    def list_issues(
        self,
        *,
        state: str = "open",
        labels: list[str] | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]] | None: ...

    def create_issue(
        self, title: str, body: str, labels: list[str] | None = None,
    ) -> int | None: ...

    def close_issue(
        self, number: int, *, comment: str | None = None,
    ) -> None: ...

    def comment_on_issue(self, number: int, body: str) -> None: ...

    def get_pr_base_branch(self, pr_number: int) -> str | None: ...

    def get_default_branch_sha(self) -> BranchHead: ...

    def get_file_text(
        self, path: str, sha: str, *, max_bytes: int = ...,
    ) -> str | None: ...

    def get_pr_meta(self, pr_number: int) -> PRMeta: ...

    def get_viewer(self) -> Actor: ...

    def get_pr_reviews(self, pr_number: int) -> list[ReviewRecord]: ...

    def get_pr_issue_comments(self, pr_number: int) -> list[CommentRecord]: ...

    def list_open_issues(self, *, labels: Sequence[str] = ()) -> list[IssueRecord]: ...

    def get_push_permission(self, login: str) -> bool: ...

    def get_pr_files(self, pr_number: int) -> PRFileList: ...

    def get_pr_commits(self, pr_number: int) -> list[CommitRecord]: ...

    def get_closing_issue_refs(self, pr_number: int) -> list[IssueRef]: ...

    def get_issue(self, number: int) -> IssueText: ...

    def get_open_prs_for_commit(self, sha: str) -> list[int]: ...

    def get_open_prs_at_head(self, sha: str) -> list[int]: ...

    def get_merge_base(self, base_branch: str, head_sha: str) -> str: ...


# Largest file get_file_text returns by default.
DEFAULT_MAX_FILE_BYTES = 64 * 1024


def quote_path(path: str) -> str:
    """URL-encode each ``/``-separated part of *path* for a REST endpoint."""
    return "/".join(quote(part, safe="") for part in path.split("/"))


class GitHubClient:
    """GitHub CLI (``gh``) client for code review operations."""

    def __init__(
        self,
        repo: str | None = None,
        *,
        workspace: Path | None = None,
        timeout: int = 30,
        host: str | None = None,
    ) -> None:
        """*host* is the GitHub host for every ``gh`` call (``GH_HOST``);
        ``None`` leaves the environment as it is (:func:`answerable.provider.gh_env`)."""
        self._repo = repo
        self._cwd = str(workspace) if workspace else None
        self._timeout = timeout
        self._host = host or None
        self._viewer: Actor | None = None
        self._push: dict[str, bool] = {}

    def _repo_args(self) -> list[str]:
        """Return ``['--repo', repo]`` when a repo is configured, else ``[]``."""
        return ["--repo", self._repo] if self._repo else []

    def _run(
        self,
        cmd: list[str],
        *,
        timeout: int | None = None,
        input_data: str | None = None,
        exact: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        """Run a gh command, raising :class:`GitHubError` on failure.

        With *exact*, the output is the UTF-8 text gh wrote, every carriage
        return kept: text mode would turn a lone ``\\r`` into a line break.
        A byte that is not UTF-8 (a Latin-1 file in a diff) is kept as a lone
        surrogate, U+DC80 to U+DCFF (``surrogateescape``), so the text still
        says exactly which bytes gh wrote and never fails to decode.
        """
        try:
            if exact:
                done = subprocess.run(
                    cmd,
                    capture_output=True,
                    check=True,
                    timeout=self._timeout if timeout is None else timeout,
                    cwd=self._cwd,
                    input=None if input_data is None else input_data.encode("utf-8"),
                    env=gh_env(self._host),
                )
                return subprocess.CompletedProcess(
                    done.args, done.returncode, done.stdout.decode("utf-8", "surrogateescape"),
                    done.stderr.decode("utf-8", errors="replace"),
                )
            return subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                check=True,
                timeout=self._timeout if timeout is None else timeout,
                cwd=self._cwd,
                input=input_data,
                env=gh_env(self._host),
            )
        except subprocess.CalledProcessError as exc:
            parts = [f"{_COMMAND_LINE_PREFIX} (exit {exc.returncode}): {exc.cmd}"]
            stderr = exc.stderr if isinstance(exc.stderr, str) else (exc.stderr or b"").decode(errors="replace")
            stdout = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout or b"").decode(errors="replace")
            if stderr.strip():
                parts.append(f"stderr: {stderr.strip()}")
            if stdout.strip():
                parts.append(f"stdout: {stdout.strip()}")
            match = _HTTP_STATUS_RE.search(stderr)
            raise GitHubError(
                "\n".join(parts), status=int(match.group(1)) if match else None,
            ) from exc
        except (subprocess.TimeoutExpired, FileNotFoundError) as exc:
            raise GitHubError(str(exc)) from exc

    # -- Must-succeed methods -----------------------------------------------

    def post_pr_review(
        self, pr_number: int, payload: dict[str, Any],
    ) -> None:
        if not self._repo:
            raise GitHubError("Cannot post review: no repo configured")
        self._run(
            [
                "gh", "api",
                f"repos/{self._repo}/pulls/{pr_number}/reviews",
                "--method", "POST",
                "--input", "-",
            ],
            input_data=json.dumps(payload),
        )

    def check_connectivity(self, pr_number: int) -> None:
        """Probe that the PR is reachable, raising on a gh/GraphQL outage.

        The reply-coverage gate (:meth:`PRReviewer.find_unreplied_comments`)
        calls this first so a genuine outage surfaces as a raised
        :class:`GitHubError`, failing the gate closed, before it reads
        anything.  Succeeds silently when the PR is reachable.

        The audit reads two independent GitHub API surfaces with separate
        rate-limit pools and failure modes, so both are probed: the REST
        endpoint (``gh pr view``, behind the overflow review bodies and the
        ack roll-up) and the GraphQL endpoint (``gh api graphql``, behind the
        inline review threads — the audit's primary data source).
        The GraphQL probe is skipped only when the repo isn't ``owner/repo``;
        :meth:`get_pr_review_threads` then raises.
        """
        self._run([
            "gh", "pr", "view", str(pr_number),
            *self._repo_args(),
            "--json", "number",
        ])
        parts = self._valid_repo_parts()
        if parts is None:
            return
        owner, repo = parts
        self._run([
            "gh", "api", "graphql",
            "-f", (
                "query=query($owner:String!,$repo:String!,$pr:Int!){"
                "repository(owner:$owner,name:$repo){"
                "pullRequest(number:$pr){number}}}"
            ),
            "-f", f"owner={owner}",
            "-f", f"repo={repo}",
            "-F", f"pr={pr_number}",
        ])

    def get_pr_diff(self, pr_number: int) -> str:
        """Fetch the full branch diff for the PR (base branch to HEAD).

        ``""`` means the PR really changes nothing.  GitHub refusing the diff
        as too large raises :class:`DiffTooLargeError`; read
        :meth:`get_pr_files` instead.
        """
        try:
            return self._run([
                "gh", "pr", "diff", str(pr_number),
                *self._repo_args(),
            ]).stdout
        except GitHubError as exc:
            if exc.status == 406 or _DIFF_TOO_LARGE_RE.search(str(exc)):
                raise DiffTooLargeError(str(exc), status=406) from exc
            raise

    def get_pr_files(self, pr_number: int) -> PRFileList:
        """The PR's changed files with their patches, from ``pulls/{n}/files``.

        Read page by page, up to the :data:`MAX_LISTED_FILES` GitHub lists;
        ``total`` is the PR's ``changedFiles``.  Raises :class:`GitHubError`
        on a failed or malformed read.
        """
        repo = self._require_repo()
        total = self._view_pr(pr_number, "changedFiles").get("changedFiles")
        files: list[PRFile] = []
        for page in range(1, MAX_LISTED_FILES // _REST_PAGE + 1):
            items = self._api_json(
                f"repos/{repo}/pulls/{pr_number}/files?per_page={_REST_PAGE}&page={page}",
            )
            if not isinstance(items, list):
                raise GitHubError(f"Could not read the files of PR #{pr_number}: no list")
            for item in items:
                if not isinstance(item, dict) or not isinstance(item.get("filename"), str):
                    raise GitHubError(f"Could not read the files of PR #{pr_number}: a file has no name")
                status, previous, patch = item.get("status"), item.get("previous_filename"), item.get("patch")
                files.append(PRFile(
                    path=item["filename"],
                    status=status if isinstance(status, str) else "modified",
                    previous_path=previous if isinstance(previous, str) else "",
                    patch=patch if isinstance(patch, str) and patch else None,
                    changes=_int_or_zero(item.get("changes")),
                ))
            if len(items) < _REST_PAGE:
                break
        return PRFileList(
            files=tuple(files),
            total=total if isinstance(total, int) and not isinstance(total, bool) else None,
        )

    def get_open_prs_for_commit(self, sha: str) -> list[int]:
        """The numbers of open pull requests into this repository whose head
        commit is *sha*, from ``commits/{sha}/pulls``.

        Never all of them: GitHub lists there only the pull requests whose
        head branch is in this repository, never one from a fork, and for a
        commit already on the default branch only the merged pull request
        that brought it there; :meth:`get_open_prs_at_head` depends on
        neither.  The list also names pull requests that only contain the
        commit, and ones from a branch here into another repository, whose
        numbers are that repository's; both are left out.  A first page
        that is full (more may follow), and any failed or malformed read,
        an entry whose base repository is not named included, raise
        :class:`GitHubError`.
        """
        repo = self._require_repo()
        if not _COMMIT_SHA_RE.fullmatch(sha or ""):
            raise GitHubError("Not a commit ID")
        items = self._api_json(f"repos/{repo}/commits/{sha}/pulls?per_page={_REST_PAGE}")
        if not isinstance(items, list):
            raise GitHubError("Could not list the pull requests of a commit: no list")
        if len(items) >= _REST_PAGE:
            raise GitHubError(
                f"{len(items)} or more pull requests contain the commit, more than are read",
            )
        numbers: list[int] = []
        for item in items:
            if not isinstance(item, dict):
                raise GitHubError("Could not list the pull requests of a commit: bad entry")
            number = item.get("number")
            head = item.get("head")
            state = item.get("state")
            base = item.get("base")
            base_repo = base.get("repo") if isinstance(base, dict) else None
            into = base_repo.get("full_name") if isinstance(base_repo, dict) else None
            if (
                not isinstance(number, int) or isinstance(number, bool) or number <= 0
                or not isinstance(head, dict) or not isinstance(state, str)
                or not isinstance(into, str)
            ):
                raise GitHubError("Could not list the pull requests of a commit: bad entry")
            if state == "open" and head.get("sha") == sha and into.casefold() == repo.casefold():
                numbers.append(number)
        return numbers

    def get_open_prs_at_head(self, sha: str) -> list[int]:
        """The numbers of the open pull requests whose head commit is *sha*,
        from the repository's whole list of open pull requests.

        Unlike :meth:`get_open_prs_for_commit`, the answer does not depend on
        whether *sha* is on the default branch.  Read page by page; more
        than :data:`MAX_PAGES` pages, and any failed or malformed read, raise
        :class:`GitHubError`.
        """
        if not _COMMIT_SHA_RE.fullmatch(sha or ""):
            raise GitHubError("Not a commit ID")
        parts = self._valid_repo_parts()
        if parts is None:
            raise GitHubError("No valid owner/repo configured")
        owner, repo = parts
        nodes = self._paginate(
            _OPEN_PRS_QUERY, {"owner": owner, "repo": repo},
            ("repository", "pullRequests"), "open pull requests",
        )
        numbers: list[int] = []
        for node in nodes:
            number = node.get("number") if isinstance(node, dict) else None
            head = node.get("headRefOid") if isinstance(node, dict) else None
            if (
                not isinstance(number, int) or isinstance(number, bool) or number <= 0
                or not isinstance(head, str)
            ):
                raise GitHubError("Could not list the open pull requests: bad entry")
            if head == sha:
                numbers.append(number)
        return numbers

    def get_pr_commits(self, pr_number: int) -> list[CommitRecord]:
        """The PR's commits, oldest first, with their linked accounts.

        From ``pulls/{n}/commits``.  GitHub lists at most
        :data:`MAX_LISTED_COMMITS`; a PR with that many raises
        :class:`GitHubError`, as does any failed or malformed read, since
        the commits past them are not known.
        """
        repo = self._require_repo()
        records: list[CommitRecord] = []
        for page in range(1, MAX_LISTED_COMMITS // _REST_PAGE + 2):
            items = self._api_json(
                f"repos/{repo}/pulls/{pr_number}/commits?per_page={_REST_PAGE}&page={page}",
            )
            if not isinstance(items, list):
                raise GitHubError(f"Could not read the commits of PR #{pr_number}: no list")
            for item in items:
                if not isinstance(item, dict) or not isinstance(item.get("sha"), str):
                    raise GitHubError(f"Could not read the commits of PR #{pr_number}: a commit has no ID")
                commit = item.get("commit")
                verification = commit.get("verification") if isinstance(commit, dict) else None
                records.append(CommitRecord(
                    sha=item["sha"],
                    author=_rest_actor(item.get("author")),
                    committer=_rest_actor(item.get("committer")),
                    verified=isinstance(verification, dict) and verification.get("verified") is True,
                ))
            if len(items) < _REST_PAGE:
                break
        if len(records) >= MAX_LISTED_COMMITS:
            raise GitHubError(
                f"PR #{pr_number} has {MAX_LISTED_COMMITS} or more commits, more than GitHub lists",
            )
        return records

    def get_pr_head_sha(self, pr_number: int) -> str:
        """The PR's head commit, raising :class:`GitHubError` if GitHub gave none."""
        sha = self._view_pr(pr_number, "headRefOid").get("headRefOid")
        if not isinstance(sha, str) or not _COMMIT_SHA_RE.fullmatch(sha):
            raise GitHubError("gh pr view returned no head commit")
        return sha

    def _view_pr(self, pr_number: int, fields: str) -> dict[str, Any]:
        """Return *fields* of the PR, raising :class:`GitHubError` on failure."""
        result = self._run([
            "gh", "pr", "view", str(pr_number),
            *self._repo_args(),
            "--json", fields,
        ])
        try:
            data = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise GitHubError(f"gh pr view returned invalid JSON for {fields}") from exc
        if not isinstance(data, dict):
            raise GitHubError(f"gh pr view returned no object for {fields}")
        return data

    def get_pr_info(self, pr_number: int) -> dict[str, str]:
        data = self._view_pr(pr_number, "title,body")
        return {
            "title": data.get("title", ""),
            "body": data.get("body", ""),
        }

    def get_pr_base_branch(self, pr_number: int) -> str | None:
        """Return the base branch name for a PR, or ``None`` on failure."""
        try:
            result = self._run([
                "gh", "pr", "view", str(pr_number),
                *self._repo_args(),
                "--json", "baseRefName",
            ])
            data = json.loads(result.stdout)
            branch = str(data.get("baseRefName", ""))
            if branch:
                return branch
        except (GitHubError, json.JSONDecodeError):
            logger.warning("Failed to fetch PR base branch", exc_info=True)
        return None

    def _require_repo(self) -> str:
        if self._valid_repo_parts() is None or self._repo is None:
            raise GitHubError("No valid owner/repo configured")
        return self._repo

    def _api_json(self, endpoint: str) -> Any:
        """GET *endpoint* and return its JSON, raising :class:`GitHubError`."""
        result = self._run(["gh", "api", endpoint])
        try:
            return json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise GitHubError(f"gh api {endpoint} returned invalid JSON") from exc

    def get_default_branch_sha(self) -> BranchHead:
        """Return the repository's default branch and the commit it points at.

        Read once per run, so every trusted file comes from the same commit.
        The branch is resolved as ``heads/<name>``, never as a bare name that
        a tag could shadow.  Raises :class:`GitHubError` on any failure.
        """
        repo = self._require_repo()
        data = self._api_json(f"repos/{repo}")
        branch = data.get("default_branch") if isinstance(data, dict) else None
        if not isinstance(branch, str) or not branch or len(branch) > 255 or any(
            ord(ch) < 32 or ord(ch) == 127 for ch in branch
        ):
            raise GitHubError(f"Could not read the default branch of {repo}")
        return BranchHead(name=branch, sha=self._branch_sha(repo, branch))

    def _branch_sha(self, repo: str, branch: str) -> str:
        """The commit *branch* points at, resolved as ``heads/<name>``, never
        as a bare name that a tag could shadow."""
        result = self._run([
            "gh", "api",
            "-H", "Accept: application/vnd.github.sha",
            f"repos/{repo}/commits/heads/{quote_path(branch)}",
        ])
        sha = result.stdout.strip()
        if not _COMMIT_SHA_RE.fullmatch(sha):
            raise GitHubError(f"Could not read the head commit of the branch {branch}")
        return sha

    def get_merge_base(self, base_branch: str, head_sha: str) -> str:
        """The merge base of *base_branch*'s head commit and *head_sha*.

        From ``compare/{base}...{head}`` with both sides as commit IDs.
        Raises :class:`GitHubError` on a failed or malformed read.
        """
        repo = self._require_repo()
        if not _COMMIT_SHA_RE.fullmatch(head_sha or ""):
            raise GitHubError("Not a commit ID")
        if not _branch_name_ok(base_branch):
            raise GitHubError("Not a branch name")
        base = self._branch_sha(repo, base_branch)
        result = self._run([
            "gh", "api", f"repos/{repo}/compare/{base}...{head_sha}?per_page=1",
            "--jq", ".merge_base_commit.sha",
        ])
        sha = result.stdout.strip()
        if not _COMMIT_SHA_RE.fullmatch(sha):
            raise GitHubError("Could not read the merge base")
        return sha

    # -- Comment commands (answerable.commands) -----------------------------

    def get_pr_head(self, pr_number: int) -> PRHead:
        """*pr_number*'s head commit and whether it is from a fork.

        Unlike :meth:`get_pr_meta`, an answer without both raises
        :class:`GitHubError` rather than reading as "not a fork".
        """
        data = self._view_pr(_positive(pr_number), "headRefOid,isCrossRepository")
        sha = data.get("headRefOid")
        cross = data.get("isCrossRepository")
        if not isinstance(sha, str) or not _COMMIT_SHA_RE.fullmatch(sha) or not isinstance(cross, bool):
            raise GitHubError(f"Could not read the head commit of PR #{pr_number}")
        return PRHead(sha=sha, cross_repository=cross)

    def list_check_runs(self, sha: str, name: str) -> list[CheckRun]:
        """Every check run named *name* on commit *sha*, from any app.

        Read page by page, up to :data:`MAX_CHECK_RUN_PAGES` pages of 100;
        more than that raises :class:`GitHubError`, as does a failed or
        malformed read.
        """
        repo = self._require_repo()
        if not _COMMIT_SHA_RE.fullmatch(sha or ""):
            raise GitHubError("Not a commit ID")
        runs: list[Any] = []
        total: object = None
        complete = False
        for page in range(1, MAX_CHECK_RUN_PAGES + 1):
            data = self._api_json(
                f"repos/{repo}/commits/{sha}/check-runs?check_name={quote(name, safe='')}"
                f"&filter=all&per_page={_REST_PAGE}&page={page}",
            )
            items = data.get("check_runs") if isinstance(data, dict) else None
            total = data.get("total_count") if isinstance(data, dict) else None
            if not isinstance(items, list):
                raise GitHubError("Could not read the commit's check runs: no list")
            runs.extend(items)
            if len(items) < _REST_PAGE or (isinstance(total, int) and len(runs) >= total):
                complete = True
                break
        if (isinstance(total, int) and total > len(runs)) or not complete:
            shown = total if isinstance(total, int) else f"More than {len(runs)}"
            raise GitHubError(f"{shown} check runs named {name}, more than are read")
        found: list[CheckRun] = []
        for item in runs:
            ident = item.get("id") if isinstance(item, dict) else None
            status = item.get("status") if isinstance(item, dict) else None
            if not isinstance(ident, int) or isinstance(ident, bool) or not isinstance(status, str):
                raise GitHubError("Could not read the commit's check runs: bad entry")
            conclusion = item.get("conclusion")
            app = item.get("app")
            slug = app.get("slug") if isinstance(app, dict) else None
            found.append(CheckRun(
                id=ident, status=status,
                conclusion=conclusion if isinstance(conclusion, str) else "",
                app=slug if isinstance(slug, str) else "",
            ))
        return found

    def get_job(self, job_id: int) -> JobInfo:
        """The workflow run and status of GitHub Actions job *job_id*."""
        repo = self._require_repo()
        data = self._api_json(f"repos/{repo}/actions/jobs/{_positive(job_id)}")
        run_id = data.get("run_id") if isinstance(data, dict) else None
        status = data.get("status") if isinstance(data, dict) else None
        if not isinstance(run_id, int) or isinstance(run_id, bool) or not isinstance(status, str):
            raise GitHubError(f"Could not read job {job_id}")
        return JobInfo(run_id=run_id, status=status)

    def get_run_status(self, run_id: int) -> str:
        """The status of workflow run *run_id* (``completed`` once every job is done)."""
        repo = self._require_repo()
        data = self._api_json(f"repos/{repo}/actions/runs/{_positive(run_id)}")
        status = data.get("status") if isinstance(data, dict) else None
        if not isinstance(status, str):
            raise GitHubError(f"Could not read workflow run {run_id}")
        return status

    def rerun_job(self, job_id: int) -> None:
        """Re-run GitHub Actions job *job_id* (and the jobs that need it)."""
        repo = self._require_repo()
        self._run([
            "gh", "api", "--method", "POST",
            f"repos/{repo}/actions/jobs/{_positive(job_id)}/rerun", "--silent",
        ])

    def add_reaction(self, comment_id: int, content: str) -> None:
        """React with *content* (one of :data:`REACTIONS`) to conversation comment *comment_id*."""
        repo = self._require_repo()
        if content not in REACTIONS:
            raise GitHubError("Not a reaction Answerable adds")
        self._run([
            "gh", "api", "--method", "POST",
            f"repos/{repo}/issues/comments/{_positive(comment_id)}/reactions",
            "-f", f"content={content}", "--silent",
        ])

    def create_issue_comment(self, number: int, body: str) -> None:
        """Post *body* as a conversation comment on issue or pull request *number*.

        Unlike :meth:`comment_on_issue`, a failure raises :class:`GitHubError`.
        """
        repo = self._require_repo()
        self._run(
            [
                "gh", "api", "--method", "POST",
                f"repos/{repo}/issues/{_positive(number)}/comments", "--input", "-", "--silent",
            ],
            input_data=json.dumps({"body": body}),
        )

    def get_file_text(
        self, path: str, sha: str, *, max_bytes: int = DEFAULT_MAX_FILE_BYTES,
    ) -> str | None:
        """Return the UTF-8 text of *path* at commit *sha*, or ``None`` if absent.

        Only a 404 means absent; call it after a read of the repository has
        succeeded, so a 404 is the file's.  Anything but a plain file (a
        directory, symlink or submodule), a file over *max_bytes*, and content
        that is not base64 or not UTF-8 raise :class:`FileContentError`; any
        other error raises :class:`GitHubError`.
        """
        repo = self._require_repo()
        problem = validate_repo_path(path)
        if problem:
            raise GitHubError(f"Not a repository path ({problem})")
        if not _COMMIT_SHA_RE.fullmatch(sha):
            raise GitHubError("Not a commit ID")
        endpoint = f"repos/{repo}/contents/{quote_path(path)}?ref={sha}"
        try:
            data = self._api_json(endpoint)
        except GitHubError as exc:
            if exc.status == 404:
                return None
            raise
        if not isinstance(data, dict) or data.get("type") != "file":
            raise FileContentError(f"{path} is not a file", reason="not a file")
        size = data.get("size")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise GitHubError(f"{path} has no size")
        if size > max_bytes:
            raise FileContentError(
                f"{path} is {size} bytes, over the {max_bytes}-byte limit", reason="too large",
            )
        content = data.get("content")
        if data.get("encoding") != "base64" or not isinstance(content, str):
            raise FileContentError(f"{path} did not come back as base64", reason="not base64")
        try:
            raw = base64.b64decode("".join(content.split()), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise FileContentError(f"{path} did not come back as base64", reason="not base64") from exc
        if len(raw) > max_bytes:
            raise FileContentError(f"{path} is over the {max_bytes}-byte limit", reason="too large")
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise FileContentError(f"{path} is not UTF-8 text", reason="not UTF-8 text") from exc

    def get_pr_meta(self, pr_number: int) -> PRMeta:
        """Return the PR's metadata (never its files), raising on failure."""
        data = self._view_pr(
            pr_number,
            "title,body,isDraft,labels,author,baseRefName,headRefOid,"
            "headRefName,isCrossRepository",
        )

        def text(key: str) -> str:
            value = data.get(key)
            return value if isinstance(value, str) else ""

        author = data.get("author")
        author = author if isinstance(author, dict) else {}
        login = author.get("login")
        labels = data.get("labels")
        return PRMeta(
            title=text("title"),
            body=text("body"),
            is_draft=data.get("isDraft") is True,
            labels=tuple(
                label["name"] for label in (labels if isinstance(labels, list) else [])
                if isinstance(label, dict) and isinstance(label.get("name"), str)
            ),
            author_login=login if isinstance(login, str) else "",
            author_is_bot=author.get("is_bot") is True,
            base_ref=text("baseRefName"),
            head_sha=text("headRefOid"),
            head_ref=text("headRefName"),
            is_cross_repository=data.get("isCrossRepository") is True,
        )

    def _valid_repo_parts(self) -> tuple[str, str] | None:
        """Split repo into (owner, name). Returns None if format is invalid."""
        if not self._repo or self._repo.count("/") != 1:
            return None
        owner, name = self._repo.split("/")
        if not owner or not name:
            return None
        return owner, name

    def _graphql(self, query: str, variables: dict[str, str | int | None], what: str) -> dict[str, Any]:
        """Run one GraphQL *query* and return its ``data``.

        Raises :class:`GitHubError` on a failed call, a reply that is not
        JSON, and any GraphQL error, even beside partial data.  Strings go
        as ``-f`` (raw, so a value is never read as ``@file``), integers as
        ``-F``; ``None`` leaves the variable out.
        """
        cmd = ["gh", "api", "graphql", "-f", f"query={query}"]
        for name, value in variables.items():
            if value is None:
                continue
            if isinstance(value, int):
                cmd += ["-F", f"{name}={value}"]
            else:
                cmd += ["-f", f"{name}={value}"]
        result = self._run(cmd)
        try:
            data = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise GitHubError(f"Could not read {what}: GitHub's reply is not JSON") from exc
        if not isinstance(data, dict) or data.get("errors") or not isinstance(data.get("data"), dict):
            raise GitHubError(f"Could not read {what}: {result.stdout:.500}")
        payload: dict[str, Any] = data["data"]
        return payload

    @staticmethod
    def _page_of(page: Any, what: str, *, exact: bool) -> tuple[list[Any], str | None]:
        """A connection *page*'s nodes and the cursor of the page after it.

        The cursor is ``None`` on the last page.  Raises :class:`GitHubError`
        for a page that leaves the list incomplete: no node list, no
        ``pageInfo``, or a next page without a cursor.  An *exact* page also
        needs ``hasNextPage`` to be a boolean and every node to be an object,
        since a null node is an item GitHub could not return.
        """
        items = page.get("nodes") if isinstance(page, dict) else None
        info = page.get("pageInfo") if isinstance(page, dict) else None
        if not isinstance(items, list) or not isinstance(info, dict):
            raise GitHubError(f"Could not read {what}: GitHub returned no list")
        more = info.get("hasNextPage")
        if exact and (not isinstance(more, bool) or not all(isinstance(n, dict) for n in items)):
            raise GitHubError(f"Could not read {what}: GitHub returned part of a page")
        if more is not True:
            return items, None
        cursor = info.get("endCursor")
        if not isinstance(cursor, str) or not cursor:
            raise GitHubError(f"Could not read {what}: no cursor for the next page")
        return items, cursor

    def _paginate(
        self,
        query: str,
        variables: dict[str, str | int | None],
        path: tuple[str, ...],
        what: str,
        *,
        max_pages: int = MAX_PAGES,
        strict: bool = True,
        exact: bool = False,
        after: str | None = None,
    ) -> list[Any]:
        """Every node of the connection at *path* in *query*'s data, page by page.

        *query* takes ``$after``; the first page read is the one after
        *after*.  Past *max_pages* a *strict* read raises :class:`GitHubError`
        (fail closed); otherwise it returns what it read.  A page without
        ``pageInfo`` or a node list raises.  An *exact* read also raises on
        a malformed page (:meth:`_page_of`) and on a cursor GitHub returned
        before, so it never takes part of a list for all of it.
        """
        nodes: list[Any] = []
        seen = {after}
        for _page in range(max_pages):
            data: Any = self._graphql(query, {**variables, "after": after}, what)
            for key in path:
                data = data.get(key) if isinstance(data, dict) else None
            items, cursor = self._page_of(data, what, exact=exact)
            nodes.extend(items)
            if cursor is None:
                return nodes
            if exact and cursor in seen:
                raise GitHubError(f"Could not read {what}: GitHub returned the same page cursor twice")
            seen.add(cursor)
            after = cursor
        if strict:
            raise GitHubError(
                f"Could not read {what}: more than {max_pages} pages, so the read "
                "stops rather than act on part of them",
            )
        logger.warning("Read the first %d pages of %s only", max_pages, what)
        return nodes

    def _graphql_pages(
        self,
        query: str,
        args: list[str],
        path: tuple[str, ...],
        error: str,
        *,
        after: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return the nodes of every page of the connection at *path*.

        *query* takes an optional ``$after`` cursor and selects
        ``pageInfo{hasNextPage endCursor}``; *args* are its other variables as
        ``gh`` flags.  Raises :class:`GitHubError` with *error* if any page
        can't be read in full, so a caller never takes part of a list for all.
        """
        nodes: list[dict[str, Any]] = []
        seen = {after}
        while True:
            cmd = ["gh", "api", "graphql", "-f", f"query={query}", *args]
            if after is not None:
                cmd.extend(["-f", f"after={after}"])
            stdout = self._run(cmd).stdout
            try:
                data = json.loads(stdout)
                if data.get("errors"):
                    raise TypeError("the response has errors")
                connection = data["data"]
                for key in path:
                    connection = connection[key]
                page, after = _read_page(connection)
            except (json.JSONDecodeError, AttributeError, KeyError, TypeError) as exc:
                raise GitHubError(f"{error}: {stdout:.500}") from exc
            nodes.extend(page)
            if after is None:
                return nodes
            if after in seen:
                raise GitHubError(f"{error}: GitHub returned the same page cursor twice")
            seen.add(after)

    def get_pr_review_threads(
        self, pr_number: int,
    ) -> list[dict[str, Any]]:
        """Return every review thread of the PR, each with all its comments.

        Raises :class:`GitHubError` if any of them can't be read: a thread or a
        reply left out here would look answered to the reply-coverage gate.
        """
        parts = self._valid_repo_parts()
        if parts is None:
            raise GitHubError(
                f"Could not read review threads: repo must be owner/repo, not {self._repo!r}",
            )
        owner, repo = parts
        error = f"Could not read all review threads for PR #{pr_number}"
        threads = self._graphql_pages(
            "query($owner:String!,$repo:String!,$pr:Int!,$after:String){"
            "repository(owner:$owner,name:$repo){"
            "pullRequest(number:$pr){"
            f"reviewThreads(first:100,after:$after){{{_PAGE_INFO} nodes{{"
            "id isResolved isOutdated resolvedBy{__typename login} "
            f"comments(first:100){{{_THREAD_COMMENTS}}}"
            "}}"
            "}}}",
            ["-f", f"owner={owner}", "-f", f"repo={repo}", "-F", f"pr={pr_number}"],
            ("repository", "pullRequest", "reviewThreads"),
            error,
        )
        for thread in threads:
            try:
                comments, after = _read_page(thread["comments"])
                if after is not None:
                    comments = comments + self._graphql_pages(
                        "query($id:ID!,$after:String){node(id:$id){"
                        "... on PullRequestReviewThread{"
                        f"comments(first:100,after:$after){{{_THREAD_COMMENTS}}}"
                        "}}}",
                        ["-f", f"id={thread['id']}"],
                        ("node", "comments"),
                        error,
                        after=after,
                    )
            except (KeyError, TypeError) as exc:
                raise GitHubError(f"{error}: a thread's comments are incomplete") from exc
            thread["comments"]["nodes"] = comments
        return threads

    def get_viewer(self) -> Actor:
        """Who the token belongs to: the identity Answerable posts as.

        Read once per client from GraphQL ``viewer`` (REST ``/user`` refuses an
        Actions token).  ``viewer`` is typed ``User``, so a bot's comes back
        as ``name[bot]`` typed ``User`` (:func:`~answerable.identity.user_actor_of`).
        Raises :class:`GitHubError` when it cannot be told.
        """
        if self._viewer is not None:
            return self._viewer
        data = self._graphql("query{viewer{__typename login}}", {}, "the token's account")
        actor = user_actor_of(data.get("viewer"))
        if actor is None:
            raise GitHubError("Could not tell which account the token belongs to")
        self._viewer = actor
        return actor

    def _pr_connection(self, pr_number: int, query: str, key: str, what: str) -> list[Any]:
        parts = self._valid_repo_parts()
        if parts is None:
            raise GitHubError("No valid owner/repo configured")
        owner, repo = parts
        return self._paginate(
            query, {"owner": owner, "repo": repo, "pr": pr_number},
            ("repository", "pullRequest", key), what,
        )

    def get_pr_reviews(self, pr_number: int) -> list[ReviewRecord]:
        """Every submitted review of the PR, oldest first, with authors and edits.

        Paginated like :meth:`get_pr_review_threads`, and fails closed the same way.
        """
        records: list[ReviewRecord] = []
        for node in self._pr_connection(
            pr_number, _REVIEWS_QUERY, "reviews", f"reviews of PR #{pr_number}",
        ):
            if not isinstance(node, dict):
                continue
            commit = node.get("commit")
            oid = commit.get("oid") if isinstance(commit, dict) else None
            comments = node.get("comments")
            total = comments.get("totalCount") if isinstance(comments, dict) else None
            body = node.get("body")
            state = node.get("state")
            submitted = node.get("submittedAt")
            records.append(ReviewRecord(
                body=body if isinstance(body, str) else "",
                by=authorship_of(node),
                commit=oid if isinstance(oid, str) and _COMMIT_SHA_RE.fullmatch(oid) else "",
                comment_count=total if isinstance(total, int) and not isinstance(total, bool) else None,
                state=state if isinstance(state, str) else "",
                database_id=_int_or_zero(node.get("databaseId")),
                submitted_at=submitted if isinstance(submitted, str) else "",
            ))
        return records

    def get_pr_issue_comments(self, pr_number: int) -> list[CommentRecord]:
        """Every conversation comment of the PR, oldest first, with authors and edits.

        Paginated like :meth:`get_pr_review_threads`, and fails closed the same way.
        """
        records: list[CommentRecord] = []
        for node in self._pr_connection(
            pr_number, _ISSUE_COMMENTS_QUERY, "comments", f"comments of PR #{pr_number}",
        ):
            if not isinstance(node, dict):
                continue
            body = node.get("body")
            records.append(CommentRecord(
                body=body if isinstance(body, str) else "",
                by=authorship_of(node),
                database_id=_int_or_zero(node.get("databaseId")),
            ))
        return records

    def list_open_issues(self, *, labels: Sequence[str] = ()) -> list[IssueRecord]:
        """The repository's open issues, newest first, with authors and edits.

        With *labels*, only issues GitHub returns for them (the ``issues``
        connection's ``labels:`` argument, which matches any of them), so a
        large repository costs a page of its labelled issues, not of all of
        them.  Callers still check each issue's labels themselves.
        At most :data:`MAX_ISSUE_PAGES` pages: fewer issues only means fewer
        findings count as tracked.  Raises :class:`GitHubError` on a failed
        read, and :class:`ValueError` for a label that is not plain text.
        """
        for label in labels:
            if not isinstance(label, str) or not _LABEL_RE.fullmatch(label):
                raise ValueError("a label in a query is plain text")
        parts = self._valid_repo_parts()
        if parts is None:
            raise GitHubError("No valid owner/repo configured")
        owner, repo = parts
        query = _OPEN_ISSUES_QUERY
        if labels:
            names = ",".join(json.dumps(label) for label in labels)
            query = query.replace("issues(states:OPEN,", f"issues(states:OPEN,labels:[{names}],", 1)
        nodes = self._paginate(
            query, {"owner": owner, "repo": repo},
            ("repository", "issues"), "open issues", max_pages=MAX_ISSUE_PAGES, strict=False,
        )
        records: list[IssueRecord] = []
        for node in nodes:
            if not isinstance(node, dict) or not isinstance(node.get("number"), int):
                continue
            label_list = node.get("labels")
            label_nodes = label_list.get("nodes") if isinstance(label_list, dict) else None
            by = authorship_of(node)
            timeline = node.get("timelineItems")
            renames = timeline.get("nodes") if isinstance(timeline, dict) else None
            if not isinstance(renames, list):
                title_by: Actor | None = None
            elif renames:
                last = renames[-1]
                title_by = actor_of(last.get("actor")) if isinstance(last, dict) else None
            else:
                title_by = by.author
            title = node.get("title")
            body = node.get("body")
            records.append(IssueRecord(
                number=node["number"],
                title=title if isinstance(title, str) else "",
                body=body if isinstance(body, str) else "",
                labels=tuple(
                    label["name"] for label in (label_nodes if isinstance(label_nodes, list) else [])
                    if isinstance(label, dict) and isinstance(label.get("name"), str)
                ),
                by=by,
                title_by=title_by,
            ))
        return records

    def get_push_permission(self, login: str) -> bool:
        """Whether the person *login* may push to the repository.

        REST ``collaborators/{login}/permission`` and its
        ``user.permissions.push`` flag, which covers write, maintain, admin and
        custom roles built on write.  A login that is not a person's (a bot's,
        or malformed) and a 404 are ``False``; any other failure raises
        :class:`GitHubError`.  Cached per login.
        """
        name = login.strip().lower()
        if not _USER_LOGIN_RE.fullmatch(name):
            return False
        if name in self._push:
            return self._push[name]
        repo = self._require_repo()
        try:
            data = self._api_json(f"repos/{repo}/collaborators/{quote(name, safe='')}/permission")
        except GitHubError as exc:
            if exc.status != 404:
                raise
            data = {}
        user = data.get("user") if isinstance(data, dict) else None
        perms = user.get("permissions") if isinstance(user, dict) else None
        allowed = isinstance(perms, dict) and perms.get("push") is True
        self._push[name] = allowed
        return allowed

    def get_closing_issue_refs(self, pr_number: int) -> list[IssueRef]:
        """The issues the PR says it closes (``closingIssuesReferences``), at most
        :data:`MAX_CLOSING_ISSUES`, with the repository of each.

        Raises :class:`GitHubError` on a failed read.
        """
        parts = self._valid_repo_parts()
        if parts is None:
            raise GitHubError("No valid owner/repo configured")
        owner, repo = parts
        data = self._graphql(
            _CLOSING_ISSUES_QUERY, {"owner": owner, "repo": repo, "pr": pr_number},
            f"the issues PR #{pr_number} closes",
        )
        repository = data.get("repository")
        pull = repository.get("pullRequest") if isinstance(repository, dict) else None
        refs = pull.get("closingIssuesReferences") if isinstance(pull, dict) else None
        nodes = refs.get("nodes") if isinstance(refs, dict) else None
        if not isinstance(nodes, list):
            raise GitHubError(f"Could not read the issues PR #{pr_number} closes")
        found: list[IssueRef] = []
        for node in nodes:
            if not isinstance(node, dict):
                continue
            number = node.get("number")
            repository = node.get("repository")
            name = repository.get("nameWithOwner") if isinstance(repository, dict) else None
            if isinstance(number, int) and not isinstance(number, bool) and isinstance(name, str):
                found.append(IssueRef(number=number, repo=name))
        return found

    def get_issue(self, number: int) -> IssueText:
        """Issue *number* of this repository: its title and body (REST ``issues/{n}``).

        Raises :class:`GitHubError` on a failed read.
        """
        repo = self._require_repo()
        if isinstance(number, bool) or not isinstance(number, int) or number < 1:
            raise GitHubError("Not an issue number")
        data = self._api_json(f"repos/{repo}/issues/{number}")
        if not isinstance(data, dict):
            raise GitHubError(f"Could not read issue #{number}")
        title, body = data.get("title"), data.get("body")
        return IssueText(
            number=number,
            title=title if isinstance(title, str) else "",
            body=body if isinstance(body, str) else "",
        )

    def get_pr_review_bodies(self, pr_number: int) -> list[str]:
        """Fetch the bodies of a PR's submitted reviews, oldest first.

        The reply-coverage gate scans these for the reviewer's
        overflow-findings block.
        """
        reviews = self._view_pr(pr_number, "reviews").get("reviews") or []
        return [
            str(review.get("body") or "")
            for review in reviews
            if isinstance(review, dict)
        ]

    def get_pr_comment_bodies(self, pr_number: int) -> list[str]:
        """Fetch the bodies of a PR's issue comments, oldest first.

        Used to show the dedupe session what was already said.
        """
        comments = self._view_pr(pr_number, "comments").get("comments") or []
        return [
            str(comment.get("body") or "")
            for comment in comments
            if isinstance(comment, dict)
        ]

    def get_pr_comments(self, pr_number: int) -> list[dict[str, Any]]:
        """Return every issue comment of the PR, oldest first, with its author.

        Each has a ``body`` and an ``author`` (``__typename`` and ``login``, or
        null for a deleted account); ``gh pr view`` doesn't say which authors
        are bots.  The reply-coverage gate reads the overflow acknowledgements
        in them.
        """
        parts = self._valid_repo_parts()
        if parts is None:
            raise GitHubError(
                f"Could not read PR comments: repo must be owner/repo, not {self._repo!r}",
            )
        owner, repo = parts
        return self._graphql_pages(
            "query($owner:String!,$repo:String!,$pr:Int!,$after:String){"
            "repository(owner:$owner,name:$repo){"
            "pullRequest(number:$pr){"
            f"comments(first:100,after:$after){{{_PAGE_INFO} nodes{{"
            "body author{__typename login}"
            "}}}}}",
            ["-f", f"owner={owner}", "-f", f"repo={repo}", "-F", f"pr={pr_number}"],
            ("repository", "pullRequest", "comments"),
            f"Could not read all comments for PR #{pr_number}",
        )

    def get_permission(self, login: str) -> str:
        """Return *login*'s permission on the repository.

        One of ``admin``, ``write``, ``read`` and ``none``, counting every grant
        (repository, team, organisation).  GitHub reports the base role, so
        ``maintain`` is ``write`` and ``triage`` is ``read``.  A login that is no
        user's has ``none``; any other failure raises.
        """
        if not self._repo:
            raise GitHubError("Cannot read a permission: no repo configured")
        try:
            result = self._run([
                "gh", "api",
                f"repos/{self._repo}/collaborators/{quote(login, safe='')}/permission",
                "--jq", ".permission",
            ])
        except GitHubError as exc:
            if "is not a user" in str(exc):
                return "none"
            raise GitHubError(
                f"Could not read @{login}'s permission on this repository, so their "
                "reply can't be counted. The token needs metadata: read, which "
                f"github.token has by default.\n{exc}"
            ) from exc
        return result.stdout.strip()

    # -- Best-effort methods ------------------------------------------------

    def reply_to_review_comment(
        self, pr_number: int, comment_id: int, body: str,
    ) -> bool:
        """Reply to review comment *comment_id* with *body*.

        Best-effort: logs a warning and returns ``False`` on failure (or when
        no repo is configured), ``True`` once GitHub accepts the reply.
        """
        if not self._repo:
            return False
        try:
            self._run(
                [
                    "gh", "api",
                    f"repos/{self._repo}/pulls/{pr_number}/comments",
                    "--method", "POST",
                    "--input", "-",
                ],
                input_data=json.dumps({
                    "body": body,
                    "in_reply_to": comment_id,
                }),
            )
        except GitHubError:
            logger.warning(
                "Failed to reply to review comment %d", comment_id,
                exc_info=True,
            )
            return False
        return True

    def unresolve_review_thread(self, thread_id: str) -> bool:
        """Mark the review thread *thread_id* (GraphQL node ID) unresolved.

        Best-effort, like :meth:`reply_to_review_comment`: logs a warning and
        returns ``False`` on failure, ``True`` once GitHub accepts it.
        """
        if not thread_id:
            return False
        mutation = (
            "mutation($threadId:ID!){"
            "unresolveReviewThread(input:{threadId:$threadId}){thread{id isResolved}}"
            "}"
        )
        try:
            result = self._run([
                "gh", "api", "graphql",
                "-f", f"query={mutation}",
                "-f", f"threadId={thread_id}",
            ])
            data = json.loads(result.stdout or "{}")
            if not isinstance(data, dict) or data.get("errors") or data.get("data") is None:
                logger.warning(
                    "GraphQL refused to unresolve review thread %s: %.500s%s",
                    thread_id, result.stdout,
                    _thread_permission_hint(str(result.stdout or "")),
                )
                return False
            return True
        except (GitHubError, json.JSONDecodeError, AttributeError, TypeError) as exc:
            logger.warning(
                "Failed to unresolve review thread %s%s", thread_id,
                _thread_permission_hint(str(exc)), exc_info=True,
            )
            return False

    def resolve_review_thread(self, thread_id: str) -> bool:
        """Mark the review thread *thread_id* (GraphQL node ID) resolved.

        Best-effort, like :meth:`unresolve_review_thread`: logs a warning and
        returns ``False`` on failure, ``True`` once GitHub reports the thread
        resolved.
        """
        if not thread_id:
            return False
        mutation = (
            "mutation($threadId:ID!){"
            "resolveReviewThread(input:{threadId:$threadId}){thread{id isResolved}}"
            "}"
        )
        try:
            result = self._run([
                "gh", "api", "graphql",
                "-f", f"query={mutation}",
                "-f", f"threadId={thread_id}",
            ])
            data = json.loads(result.stdout or "{}")
            thread = (
                ((data.get("data") or {}).get("resolveReviewThread") or {}).get("thread") or {}
                if isinstance(data, dict) else {}
            )
            if not isinstance(data, dict) or data.get("errors") or thread.get("isResolved") is not True:
                logger.warning(
                    "GraphQL refused to resolve review thread %s: %.500s%s",
                    thread_id, result.stdout,
                    _thread_permission_hint(str(result.stdout or "")),
                )
                return False
            return True
        except (GitHubError, json.JSONDecodeError, AttributeError, TypeError) as exc:
            logger.warning(
                "Failed to resolve review thread %s%s", thread_id,
                _thread_permission_hint(str(exc)), exc_info=True,
            )
            return False

    def list_issues(
        self,
        *,
        state: str = "open",
        labels: list[str] | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]] | None:
        if not self._repo:
            return None

        cmd: list[str] = [
            "gh", "issue", "list",
            "--repo", self._repo,
            "--state", state,
            "--json", "number,title,labels,body,createdAt",
        ]
        if labels:
            for label in labels:
                cmd.extend(["--label", label])
        if limit is not None:
            cmd.extend(["--limit", str(limit)])

        try:
            result = self._run(cmd)
        except GitHubError:
            logger.warning("Failed to list issues", exc_info=True)
            return None

        try:
            raw: list[dict[str, Any]] = json.loads(result.stdout)
            return raw
        except json.JSONDecodeError:
            logger.warning("Invalid JSON from gh issue list")
            return None

    def create_issue(
        self, title: str, body: str, labels: list[str] | None = None,
    ) -> int | None:
        """Create a GitHub issue. Returns the issue number, or ``None`` on failure.

        Uses the REST API (``gh api``) instead of ``gh issue create`` because
        the latter uses GraphQL internally, which fails with the automatic
        ``GITHUB_TOKEN`` in GitHub Actions (``Resource not accessible by
        integration``).  The REST endpoint respects ``issues: write``.

        Best-effort — logs a warning and returns ``None`` on any error.
        """
        if not self._repo:
            return None

        logger.info(
            "Creating issue: title=%r, labels=%s, repo=%s",
            title, labels or [], self._repo,
        )

        payload: dict[str, Any] = {"title": title, "body": body}
        if labels:
            payload["labels"] = labels

        try:
            result = self._run(
                [
                    "gh", "api",
                    f"repos/{self._repo}/issues",
                    "--method", "POST",
                    "--input", "-",
                ],
                input_data=json.dumps(payload),
            )
        except GitHubError:
            logger.warning(
                "Failed to create issue (title=%r, labels=%s)",
                title, labels or [], exc_info=True,
            )
            return None

        try:
            data = json.loads(result.stdout)
            issue_number = int(data["number"])
            logger.info("Created issue #%d", issue_number)
            return issue_number
        except (json.JSONDecodeError, KeyError, TypeError, ValueError):
            logger.warning(
                "Could not parse issue number from response: %.500s",
                result.stdout,
            )
            return None

    def close_issue(
        self, number: int, *, comment: str | None = None,
    ) -> None:
        """Close a GitHub issue. Best-effort — logs a warning on failure."""
        if not self._repo:
            return

        cmd: list[str] = [
            "gh", "issue", "close", str(number),
            "--repo", self._repo,
        ]
        if comment:
            cmd.extend(["--comment", comment])

        try:
            self._run(cmd)
        except GitHubError:
            logger.warning("Failed to close issue #%d", number, exc_info=True)

    def comment_on_issue(self, number: int, body: str) -> None:
        """Add a comment to a GitHub issue. Best-effort — logs a warning on failure."""
        if not self._repo:
            return

        try:
            self._run([
                "gh", "issue", "comment", str(number),
                "--repo", self._repo,
                "--body", body,
            ])
        except GitHubError:
            logger.warning(
                "Failed to comment on issue #%d", number, exc_info=True,
            )
