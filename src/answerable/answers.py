"""Who can answer a finding (:class:`CanAnswer`), the one rule 0.3.0 set.

A person counts when GitHub reports ``admin`` or ``write`` permission for
them on the repository (``get_permission``); a comment's author association
does not say.  A bot (``name[bot]``) counts only when its name, without
``[bot]`` and lowercased, is in the ``trusted-bots`` setting.  An empty
login is nobody.

Each login is looked up once per run, and every caller shares the cache.  At
most :data:`MAX_PERMISSION_LOOKUPS` distinct logins are looked up; a login
past that budget is *unread*, and so is one whose lookup failed.  For a login
whose lookup failed the call site says what to assume (``strict``): 0.3.0's
value there, which leaves the finding in sight.  The replies check raises on
a failed lookup instead (``raises``), so it fails closed with the login named.

The budget never relaxes the gate: anyone with enough accounts can push a
login past it, which no one outside can do to an API error.  A login past the
budget cannot answer (``budget=False``), unless the call site says that this
reading would itself relax the gate (``budget=True``): then it takes the
reading that keeps the finding blocking or judged.

Replies that relax the gate go through :meth:`CanAnswer.counts`, which also
needs an editor other than the author to count; replies that tighten it go
through :meth:`CanAnswer.takes`, which reads the author alone (past the
budget, it takes).

The reviewer's own replies are handled by the caller: its "defect persists"
and "resolved automatically" replies never answer, and its Python-written
"Tracked in #N" escalation reply is recognised by :func:`is_tracked_reply`.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from typing import Literal

from answerable.github import GitHubError
from answerable.identity import Actor, Authorship

logger = logging.getLogger("answerable")

# How the reviewer's escalation reply starts (``PRReviewer._handle_disagreements``).
TRACKED_PREFIX = "Tracked in #"
# Most distinct people whose permission one run reads; past it, a login is
# unread and the call site's budget value decides (never one that relaxes).
MAX_PERMISSION_LOOKUPS = 50
# The permissions GitHub reports for someone who can answer.
WRITE_PERMISSIONS = frozenset({"admin", "write"})

_BOT_SUFFIX = "[bot]"

Unread = Literal["budget", "error"]


def trusted_bot_names(value: object) -> frozenset[str]:
    """The bot names a ``trusted-bots`` value lists: split on commas and
    whitespace, lowercased, without ``[bot]`` (0.3.0's parse)."""
    if isinstance(value, str):
        items: Iterable[object] = value.replace(",", " ").split()
    elif isinstance(value, (list, tuple, set, frozenset)):
        items = value
    else:
        return frozenset()
    return frozenset(
        name for item in items if isinstance(item, str)
        if (name := item.strip().lower().removesuffix(_BOT_SUFFIX))
    )


def _login_of(who: object) -> tuple[str, bool]:
    """``(login, is_bot)`` for *who*: an :class:`Actor` or a login string."""
    if isinstance(who, Actor):
        return who.login, who.is_bot or who.login.endswith(_BOT_SUFFIX)
    if isinstance(who, str):
        login = who.strip()
        return login, login.lower().endswith(_BOT_SUFFIX)
    return "", False


class CanAnswer:
    """``CanAnswer(login, s)`` (module docstring), with the run's cache.

    *permission* reads a login's permission on the repository (the code
    host's ``get_permission``); ``None`` means no one can be looked up, so
    every person is unread.  *trusted_bots* is a ``trusted-bots`` value or an
    iterable of names.
    """

    def __init__(
        self,
        permission: Callable[[str], object] | None,
        *,
        trusted_bots: object = (),
        budget: int = MAX_PERMISSION_LOOKUPS,
    ) -> None:
        self._permission = permission
        self.trusted_bots = trusted_bot_names(trusted_bots)
        self._budget = budget
        self._known: dict[str, bool] = {}
        self._unread: dict[str, Unread] = {}
        self._said_budget = False

    def __call__(
        self, who: Actor | str | None, *, strict: bool, budget: bool = False, raises: bool = False,
    ) -> bool:
        """Whether *who* can answer: *strict* when their lookup failed, and
        *budget* when they are past the run's budget (the module docstring:
        no, unless that reading would relax the gate at the call site).

        With *raises*, a failed lookup raises :class:`~answerable.github.GitHubError`
        (the replies check), and a login whose earlier lookup failed is
        looked up again.  A login past the budget is *budget* either way.
        """
        login, is_bot = _login_of(who)
        if not login:
            return False
        if is_bot:
            return login.lower().removesuffix(_BOT_SUFFIX) in self.trusted_bots
        key = login.lower()
        if key in self._known:
            return self._known[key]
        unread = self._unread.get(key)
        if unread == "budget":
            return budget
        if unread == "error" and not raises:
            return strict
        if unread is None and len(self._known) + len(self._unread) >= self._budget:
            self._unread[key] = "budget"
            if not self._said_budget:
                self._said_budget = True
                logger.warning(
                    "Read the permissions of %d people; anyone else's permission is not read "
                    "this run", self._budget,
                )
            return budget
        if self._permission is None:
            self._unread[key] = "error"
            if raises:
                raise GitHubError(f"Could not read @{login}'s permission on the repository")
            return strict
        try:
            permission = self._permission(login)
        except GitHubError as exc:
            if raises:
                raise
            if key not in self._unread:
                logger.warning("%s", exc)
            self._unread[key] = "error"
            return strict
        allowed = isinstance(permission, str) and permission.lower() in WRITE_PERMISSIONS
        self._unread.pop(key, None)
        self._known[key] = allowed
        return allowed

    def unread(self, who: Actor | str | None) -> Unread | None:
        """Why *who*'s permission is unread this run (``"budget"`` or ``"error"``), or ``None``."""
        login, is_bot = _login_of(who)
        if not login or is_bot:
            return None
        return self._unread.get(login.lower())

    @property
    def past_budget(self) -> bool:
        """Whether anyone's permission is unread this run as they were past the budget."""
        return "budget" in self._unread.values()

    def counts(self, by: object, *, raises: bool = False, budget: bool = False) -> bool:
        """Whether an item written *by* (an :class:`Authorship`) may relax the gate.

        Its author has to be able to answer, and so does an editor other
        than the author; an unread one does not (``strict=False``, and
        *budget* past the budget).
        """
        if not isinstance(by, Authorship):
            return False
        if not self(by.author, strict=False, budget=budget, raises=raises):
            return False
        return not by.edited_by_other() or self(by.editor, strict=False, budget=budget, raises=raises)

    def takes(self, by: object, *, raises: bool = False, budget: bool = True) -> bool:
        """Whether an item written *by* may tighten the gate: its author can
        answer, or is unread (``strict=True``, and *budget* past the budget).
        Editors are not read."""
        if not isinstance(by, Authorship):
            return False
        return self(by.author, strict=True, budget=budget, raises=raises)


def is_tracked_reply(body: object) -> bool:
    """Whether *body* reads as the reviewer's "Tracked in #N" escalation reply."""
    return isinstance(body, str) and body.startswith(TRACKED_PREFIX)
