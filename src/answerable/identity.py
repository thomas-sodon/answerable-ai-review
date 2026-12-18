"""Who wrote something on GitHub, compared one way everywhere.

GitHub spells one account several ways.  GraphQL gives a bot's
``author.login`` as its bare slug (``github-actions``, typed ``Bot``) and,
in fields typed ``User`` (``viewer``, ``resolvedBy``), as
``github-actions[bot]`` typed ``User`` (:func:`user_actor_of`); REST adds
``[bot]``; ``gh`` writes an app as ``app/github-actions``.  A user account may hold the bare
slug of an app.  So an identity is a pair, *is it a bot* and the normalized
login (:func:`normalize_actor`), and two are the same only when both parts
are (:func:`same_actor`).  Bare login text is never compared.

An identity GitHub did not give, or gave in a shape this module does not
know, is ``None``: unknown, which every caller treats as the strict case.
This module imports nothing from the package.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# GraphQL __typename values of an Actor.
_BOT_TYPES = frozenset({"Bot"})
_PERSON_TYPES = frozenset({"User", "Mannequin", "Organization", "EnterpriseUserAccount"})
_BOT_SUFFIX = "[bot]"
# What a login may hold once lowercased, without the [bot] suffix.
_LOGIN_RE = re.compile(r"[a-z0-9](?:[a-z0-9._-]{0,98}[a-z0-9])?")


@dataclass(frozen=True)
class Actor:
    """A GitHub account: its normalized ``login`` (lowercase; a bot's ends in
    ``[bot]``) and whether it is a bot."""

    login: str
    is_bot: bool

    @property
    def key(self) -> tuple[bool, str]:
        return (self.is_bot, self.login)

    def __str__(self) -> str:
        return self.login


def normalize_actor(login: object, kind: object) -> Actor | None:
    """The :class:`Actor` for *login*, or ``None`` when it cannot be told.

    *kind* is a GraphQL ``__typename`` (``"Bot"``, ``"User"`` ...) or an
    ``is_bot`` flag (gh, REST).  A leading ``app/`` is dropped, the login is
    lowercased, and a bot's gets ``[bot]`` if it lacks it.  A login that is
    not ASCII text, a kind that is neither, or the two disagreeing (``app/`` or
    ``[bot]`` on a person) give ``None``.
    """
    if not isinstance(login, str) or not login.isascii():
        return None
    text = login.strip().lower()
    app = text.startswith("app/")
    if app:
        text = text[len("app/"):]
    if isinstance(kind, bool):
        is_bot = kind
    elif isinstance(kind, str) and kind in _BOT_TYPES:
        is_bot = True
    elif isinstance(kind, str) and kind in _PERSON_TYPES:
        is_bot = False
    else:
        return None
    suffixed = text.endswith(_BOT_SUFFIX)
    if suffixed:
        text = text[: -len(_BOT_SUFFIX)]
    if not is_bot and (app or suffixed):
        return None
    if not _LOGIN_RE.fullmatch(text):
        return None
    return Actor(text + _BOT_SUFFIX if is_bot else text, is_bot)


def same_actor(a: Actor | None, b: Actor | None) -> bool:
    """Whether *a* and *b* are known and the same account."""
    return a is not None and b is not None and a.key == b.key


def actor_of(node: object) -> Actor | None:
    """The :class:`Actor` of a GraphQL ``{__typename login}`` object."""
    if not isinstance(node, dict):
        return None
    return normalize_actor(node.get("login"), node.get("__typename"))


def user_actor_of(node: object) -> Actor | None:
    """The :class:`Actor` of a GraphQL field typed ``User``: ``viewer``, or a
    review thread's ``resolvedBy``.

    For a bot, such a field gives the bot's ``name[bot]`` login with
    ``__typename`` ``User``, which :func:`actor_of` refuses as a person whose
    login holds ``[bot]``.  A person's login can't hold brackets, so a login
    ending in ``[bot]`` is read as a bot's whatever ``__typename`` says;
    anything else as :func:`actor_of` reads it.
    """
    if not isinstance(node, dict):
        return None
    login = node.get("login")
    if isinstance(login, str) and login.isascii() and login.strip().lower().endswith(_BOT_SUFFIX):
        return normalize_actor(login, True)
    return actor_of(node)


@dataclass(frozen=True)
class Authorship:
    """Who wrote an object, and whether anyone has edited it since.

    ``edited`` is ``True`` when GitHub reported an edit, and also when it
    did not say (the strict case); ``editor`` is who made the last edit,
    when known.
    """

    author: Actor | None = None
    edited: bool = True
    editor: Actor | None = None

    def written_by(self, actor: Actor | None) -> bool:
        """Whether *actor* wrote it and nobody else has edited it since."""
        if not same_actor(self.author, actor):
            return False
        return not self.edited or same_actor(self.editor, actor)

    def edited_by_other(self) -> bool:
        """Whether someone other than its author (or someone unknown) edited it."""
        return self.edited and not same_actor(self.editor, self.author)


UNKNOWN_AUTHORSHIP = Authorship()


def authorship_of(node: object) -> Authorship:
    """The :class:`Authorship` of a GraphQL comment, review or issue node.

    Reads ``author{__typename login}``, ``lastEditedAt`` and
    ``editor{__typename login}``.  A node without ``lastEditedAt`` counts as
    edited by someone unknown.
    """
    if not isinstance(node, dict):
        return UNKNOWN_AUTHORSHIP
    author = actor_of(node.get("author"))
    if "lastEditedAt" not in node:
        return Authorship(author=author, edited=True, editor=None)
    edited_at = node.get("lastEditedAt")
    if edited_at is None:
        return Authorship(author=author, edited=False, editor=None)
    return Authorship(author=author, edited=True, editor=actor_of(node.get("editor")))
