"""GitHub client for code review operations.

Wraps the ``gh`` CLI for PR review interactions: fetching diffs, posting
inline review comments, managing review threads, and listing issues.
"""

from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote

logger = logging.getLogger("answerable")


class GitHubError(Exception):
    """Raised when a GitHub CLI operation fails."""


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


_PAGE_INFO = "pageInfo{hasNextPage endCursor}"
_THREAD_COMMENTS = (
    f"{_PAGE_INFO} nodes{{databaseId path body line originalLine "
    "authorAssociation author{__typename login}}"
)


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


class CodeHost(Protocol):
    """Protocol for GitHub review operations — allows test doubles."""

    def get_pr_diff(self, pr_number: int) -> str: ...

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


class GitHubClient:
    """GitHub CLI (``gh``) client for code review operations."""

    def __init__(
        self,
        repo: str | None = None,
        *,
        workspace: Path | None = None,
        timeout: int = 30,
    ) -> None:
        self._repo = repo
        self._cwd = str(workspace) if workspace else None
        self._timeout = timeout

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
            )
        except subprocess.CalledProcessError as exc:
            parts = [f"gh command failed (exit {exc.returncode}): {exc.cmd}"]
            stderr = exc.stderr if isinstance(exc.stderr, str) else (exc.stderr or b"").decode(errors="replace")
            stdout = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout or b"").decode(errors="replace")
            if stderr.strip():
                parts.append(f"stderr: {stderr.strip()}")
            if stdout.strip():
                parts.append(f"stdout: {stdout.strip()}")
            raise GitHubError("\n".join(parts)) from exc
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

        ``""`` means the PR really changes nothing.
        """
        return self._run([
            "gh", "pr", "diff", str(pr_number),
            *self._repo_args(),
        ]).stdout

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

    def _valid_repo_parts(self) -> tuple[str, str] | None:
        """Split repo into (owner, name). Returns None if format is invalid."""
        if not self._repo or self._repo.count("/") != 1:
            return None
        owner, name = self._repo.split("/")
        if not owner or not name:
            return None
        return owner, name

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
