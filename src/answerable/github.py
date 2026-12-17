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
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote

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

    def _repo_args(self) -> list[str]:
        """Return ``['--repo', repo]`` when a repo is configured, else ``[]``."""
        return ["--repo", self._repo] if self._repo else []

    def _run(
        self,
        cmd: list[str],
        *,
        timeout: int | None = None,
        input_data: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Run a gh command, raising :class:`GitHubError` on failure."""
        try:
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
        The GraphQL probe is skipped only when no valid repo is
        configured, mirroring :meth:`get_pr_review_threads`, which then makes no
        GraphQL call at all (returns ``[]`` unconditionally).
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

        ``""`` means the PR really changes nothing.
        """
        return self._run([
            "gh", "pr", "diff", str(pr_number),
            *self._repo_args(),
        ]).stdout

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
        result = self._run([
            "gh", "api",
            "-H", "Accept: application/vnd.github.sha",
            f"repos/{repo}/commits/heads/{quote_path(branch)}",
        ])
        sha = result.stdout.strip()
        if not _COMMIT_SHA_RE.fullmatch(sha):
            raise GitHubError(f"Could not read the head commit of {repo}'s default branch")
        return BranchHead(name=branch, sha=sha)

    def get_file_text(
        self, path: str, sha: str, *, max_bytes: int = DEFAULT_MAX_FILE_BYTES,
    ) -> str | None:
        """Return the UTF-8 text of *path* at commit *sha*, or ``None`` if absent.

        Only a 404 means absent; call it after a read of the repository has
        succeeded, so a 404 is the file's.  Anything but a plain file (a
        directory, symlink or submodule), a file over *max_bytes*, content that
        is not base64 or not UTF-8, and any other error raise
        :class:`GitHubError`.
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
            raise GitHubError(f"{path} is not a file")
        size = data.get("size")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise GitHubError(f"{path} has no size")
        if size > max_bytes:
            raise GitHubError(f"{path} is {size} bytes, over the {max_bytes}-byte limit")
        content = data.get("content")
        if data.get("encoding") != "base64" or not isinstance(content, str):
            raise GitHubError(f"{path} did not come back as base64")
        try:
            raw = base64.b64decode("".join(content.split()), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise GitHubError(f"{path} did not come back as base64") from exc
        if len(raw) > max_bytes:
            raise GitHubError(f"{path} is over the {max_bytes}-byte limit")
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise GitHubError(f"{path} is not UTF-8 text") from exc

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

    def get_pr_review_threads(
        self, pr_number: int,
    ) -> list[dict[str, Any]]:
        parts = self._valid_repo_parts()
        if parts is None:
            return []
        owner, repo = parts
        gql_query = (
            "query($owner:String!,$repo:String!,$pr:Int!){"
            "repository(owner:$owner,name:$repo){"
            "pullRequest(number:$pr){"
            "reviewThreads(first:100){nodes{"
            "id isResolved isOutdated "
            "comments(first:100){nodes{databaseId path body line originalLine author{login}}}"
            "}}"
            "}}}"
        )
        result = self._run([
            "gh", "api", "graphql",
            "-f", f"query={gql_query}",
            "-f", f"owner={owner}",
            "-f", f"repo={repo}",
            "-F", f"pr={pr_number}",
        ])
        try:
            data = json.loads(result.stdout)
            nodes = data["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"]
            if not isinstance(nodes, list):
                raise TypeError("no thread list")
        except (json.JSONDecodeError, KeyError, TypeError) as exc:
            raise GitHubError(
                f"Could not read review threads for PR #{pr_number}: {result.stdout:.500}",
            ) from exc
        return nodes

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

        Used to locate the roll-up overflow acknowledgement comment.
        """
        comments = self._view_pr(pr_number, "comments").get("comments") or []
        return [
            str(comment.get("body") or "")
            for comment in comments
            if isinstance(comment, dict)
        ]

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
