"""Whose replies answer a finding (setting ``answer_authors``).

``any`` (the default) counts every reply, acknowledgement and dispute, as
the gate always has.  ``humans`` counts only people's.  ``write-access``
counts people with push access to the repository (REST
``collaborators/{login}/permission``, ``user.permissions.push``) and one
bot, the ``bot_login`` setting's.  Under either, an author who cannot be
told counts as nobody, and so does an item someone else edited unless the
editor counts too.

The reviewer's own replies are handled by the caller: its "defect persists"
and "resolved automatically" replies never answer, and its Python-written
"Tracked in #N" escalation reply always does (:func:`is_tracked_reply`).
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from answerable.identity import Actor, Authorship, same_actor

logger = logging.getLogger("answerable")

# How the reviewer's escalation reply starts (``PRReviewer._handle_disagreements``).
TRACKED_PREFIX = "Tracked in #"
# Most people whose push access one run reads; past it, the rest count as
# nobody (the strict side), as for tracked issues.
MAX_PERMISSION_LOOKUPS = 50


class AnswerAuthors:
    """Decides whether an item's author counts under ``answer_authors``.

    *has_push* reads a person's push access; anything but ``True`` (or an
    error) is no.  Lookups are cached per login and capped at
    :data:`MAX_PERMISSION_LOOKUPS`.
    """

    def __init__(
        self,
        mode: str,
        *,
        bot: Actor | None = None,
        has_push: Callable[[str], object] | None = None,
    ) -> None:
        self.mode = mode if mode in ("any", "humans", "write-access") else "write-access"
        self._bot = bot
        self._has_push = has_push
        self._push: dict[str, bool] = {}
        self._said_cap = False

    def counts(self, by: Authorship) -> bool:
        """Whether an item written *by* may answer a finding."""
        if self.mode == "any":
            return True
        if not isinstance(by, Authorship) or not self._actor_counts(by.author):
            return False
        if by.edited_by_other():
            return self._actor_counts(by.editor)
        return True

    def _actor_counts(self, actor: Actor | None) -> bool:
        if not isinstance(actor, Actor):
            return False
        if self.mode == "humans":
            return not actor.is_bot
        if actor.is_bot:
            return same_actor(actor, self._bot)
        cached = self._push.get(actor.login)
        if cached is not None:
            return cached
        if len(self._push) >= MAX_PERMISSION_LOOKUPS:
            if not self._said_cap:
                self._said_cap = True
                logger.warning(
                    "Read the push access of %d people; replies by anyone else do not "
                    "count as answers", MAX_PERMISSION_LOOKUPS,
                )
            return False
        allowed = False
        if self._has_push is not None:
            try:
                allowed = self._has_push(actor.login) is True
            except Exception:
                logger.warning(
                    "Could not read a reply author's access to the repository; their "
                    "replies do not count as answers", exc_info=True,
                )
        self._push[actor.login] = allowed
        return allowed


def is_tracked_reply(body: object) -> bool:
    """Whether *body* reads as the reviewer's "Tracked in #N" escalation reply."""
    return isinstance(body, str) and body.startswith(TRACKED_PREFIX)
