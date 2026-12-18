"""Which errors ``on-error: warn`` lets a review pass with (setting ``on_error``).

Only two kinds, and only in review mode, before the run has any finding:

- ``anthropic``: Claude could not be reached for want of a working
  credential, credit or quota.  The Agent SDK's
  :class:`~claude_agent_sdk.ResultError` reports HTTP 401, 403 or 429
  (after :func:`answerable.sdk.query`'s retries), or the CLI says so in
  one of a few fixed phrases (:data:`_ANTHROPIC_PHRASES`) in its errors or
  stderr.  A missing credential counts too (the CLI decides that).
- ``github``: GitHub answered 5xx, or could not be reached, while the pull
  request's metadata or diff was read (the reviewer's ``stage`` is
  ``"fetch"``).

Nothing else is ever allowed: not a diff GitHub refuses as too large (406),
a head that moved, a session cap, a disallowed tool, an unusable answer, a
failed post, a settings or trusted-file read, or any error in replies mode
or a merge queue run (the CLI checks those).  Each test reads fixed fields
or the tool's own error text, never text from the pull request.
"""

from __future__ import annotations

import re
import subprocess
from typing import Literal

from claude_agent_sdk import ProcessError, ResultError

from answerable.caps import SessionCapError
from answerable.github import DiffTooLargeError, GitHubError
from answerable.pinning import HeadMovedError
from answerable.sdk import DisallowedToolError

AllowedKind = Literal["anthropic", "github"]

# HTTP statuses of a failing Anthropic API call that mean no working
# credential, credit or quota: unauthorized, forbidden, and rate-limited
# after every retry.
_ANTHROPIC_STATUSES = frozenset({401, 403, 429})
# How the Claude Code CLI words the same.
_ANTHROPIC_PHRASES = re.compile(
    r"invalid api key|credit balance is too low|authentication_error|authentication failed"
    r"|oauth token (?:has )?expired|please run /login|billing_error|usage limit reached"
    r"|exceeded your current quota",
    re.IGNORECASE,
)
# How gh words a network failure, and an HTTP 5xx it does not put in parentheses.
_NETWORK_PHRASES = re.compile(
    r"error connecting to|connection reset by peer|connection refused|i/o timeout"
    r"|tls handshake timeout|no such host|network is unreachable"
    r"|timeout awaiting response headers|server misbehaving",
    re.IGNORECASE,
)
_HTTP_5XX_RE = re.compile(r"\bHTTP 5\d\d\b")
_NEVER_ALLOWED = (SessionCapError, DisallowedToolError, DiffTooLargeError, HeadMovedError)


def _texts(exc: ProcessError) -> list[str]:
    texts: list[str] = []
    stderr = getattr(exc, "stderr", None)
    if isinstance(stderr, str):
        texts.append(stderr)
    if isinstance(exc, ResultError):
        texts.extend(e for e in exc.errors if isinstance(e, str))
        status = exc.api_error_status
        if isinstance(exc.result, str) and (
            exc.terminal_reason == "api_error" or isinstance(status, int)
        ):
            texts.append(exc.result)
    return texts


def anthropic_unavailable(exc: BaseException) -> bool:
    """Whether *exc* says Claude had no working credential, credit or quota."""
    if not isinstance(exc, ProcessError) or isinstance(exc, _NEVER_ALLOWED):
        return False
    if isinstance(exc, ResultError):
        status = exc.api_error_status
        if isinstance(status, int) and not isinstance(status, bool) and status in _ANTHROPIC_STATUSES:
            return True
    return any(_ANTHROPIC_PHRASES.search(text) for text in _texts(exc))


def _gh_stderr(message: str) -> str:
    """The ``stderr:`` part of a :class:`GitHubError` message, or ``""``."""
    _, found, rest = message.partition("\nstderr: ")
    if not found:
        return ""
    return rest.split("\nstdout: ", 1)[0]


def github_unavailable(exc: BaseException) -> bool:
    """Whether *exc* is GitHub answering 5xx or not being reachable."""
    if not isinstance(exc, GitHubError) or isinstance(exc, _NEVER_ALLOWED):
        return False
    status = exc.status
    if isinstance(status, int) and not isinstance(status, bool):
        return 500 <= status <= 599
    if isinstance(exc.__cause__, subprocess.TimeoutExpired):
        return True
    stderr = _gh_stderr(str(exc))
    return bool(_HTTP_5XX_RE.search(stderr) or _NETWORK_PHRASES.search(stderr))


def allowed_error(exc: BaseException, *, stage: object) -> AllowedKind | None:
    """The kind of error *exc* is if ``on-error: warn`` may allow it, else ``None``.

    *stage* is the reviewer's: GitHub errors count only while it is
    ``"fetch"``.  The caller checks the mode, the event and that no finding
    exists yet.
    """
    if isinstance(exc, _NEVER_ALLOWED):
        return None
    if anthropic_unavailable(exc):
        return "anthropic"
    if stage == "fetch" and github_unavailable(exc):
        return "github"
    return None
