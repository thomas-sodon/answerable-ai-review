"""Test doubles for the host's author-aware reads.

:func:`trusted` makes a ``MagicMock`` code host answer the reads Answerable
decides trust from — who the reviewer is, who wrote the pull request, who
wrote each thread comment, review, conversation comment and open issue —
the way a pull request opened by :data:`PR_AUTHOR` and reviewed by
:data:`REVIEWER` would.  It derives them from what the older tests configure
(``get_pr_review_bodies``, ``get_pr_comment_bodies``, ``list_issues``, and
thread comments without an ``author``), read when called, so a test may
still set those afterwards:

* a thread comment without an ``author`` was written by the reviewer when
  it is a root, or a reply the reviewer writes ("Defect persists",
  "Fixed automatically", "Tracked in #"); any other reply by
  :data:`MAINTAINER`.  An ``author`` without ``__typename`` is a user,
  but ``github-actions``, which is the reviewer.  None was edited.
* a resolved thread without a ``resolvedBy`` was resolved by
  :data:`MAINTAINER`; an explicit ``"resolvedBy": None`` stays unknown.
* review bodies are the reviewer's, conversation comments and issues
  :data:`MAINTAINER`'s, who has push access.  An issue without a number
  gets one from 1000 up.  Conversation comments given the 0.3.0 way
  (``get_pr_comments``: dicts with a ``body`` and an ``author``) are
  written by that author instead.
* a person's permission (``get_permission``, which decides who can answer)
  is ``write`` when ``get_push_permission`` says they may push, else
  ``read``, unless the test gave ``get_permission`` a value of its own.
* the pull request's head is :data:`HEAD_SHA`, and no other open pull
  request shares it (the replies check's same-head-commit guard).

Tests of the strict paths build their nodes and records explicitly.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from typing import Any
from unittest.mock import DEFAULT, MagicMock

from answerable.github import CommentRecord, IssueRecord, PRMeta, ReviewRecord
from answerable.identity import Actor, Authorship, actor_of
from answerable.markers import _AUTO_RESOLVED_MARKER, _DEFECT_PERSISTS_MARKER

REVIEWER = Actor("answerable-reviewer[bot]", True)
HEAD_SHA = "1234567890abcdef1234567890abcdef12345678"
PR_AUTHOR = Actor("pr-author", False)
MAINTAINER = Actor("maintainer", False)
OUTSIDER = Actor("outsider", False)

_REVIEWER_REPLIES = (_DEFECT_PERSISTS_MARKER, _AUTO_RESOLVED_MARKER, "Tracked in #")
_MISSING = object()


def actor_node(actor: Actor) -> dict[str, str]:
    """*actor* as GraphQL gives an ``author``: a bot's login without ``[bot]``."""
    login = actor.login.removesuffix("[bot]") if actor.is_bot else actor.login
    return {"__typename": "Bot" if actor.is_bot else "User", "login": login}


def written(actor: Actor | None, *, edited_by: Actor | None = None) -> Authorship:
    """Written by *actor*; edited by *edited_by* when given."""
    if edited_by is None:
        return Authorship(author=actor, edited=False)
    return Authorship(author=actor, edited=True, editor=edited_by)


def comment_node(
    body: str, *, by: Actor = REVIEWER, edited_by: Actor | None = None, **fields: Any,
) -> dict[str, Any]:
    """A GraphQL review-thread comment node written by *by*."""
    node: dict[str, Any] = {"body": body, "author": actor_node(by)}
    node["lastEditedAt"] = "2026-01-01T00:00:00Z" if edited_by is not None else None
    node["editor"] = actor_node(edited_by) if edited_by is not None else None
    node.update(fields)
    return node


def pr_meta(author: Actor = PR_AUTHOR, **fields: Any) -> PRMeta:
    login = f"app/{author.login.removesuffix('[bot]')}" if author.is_bot else author.login
    fields.setdefault("head_sha", HEAD_SHA)
    return PRMeta(author_login=login, author_is_bot=author.is_bot, **fields)


def with_authors(node: object) -> object:
    """A copy of thread *node* whose comments without an ``author`` get the defaults."""
    if not isinstance(node, dict):
        return node
    comments = node.get("comments")
    nodes = comments.get("nodes") if isinstance(comments, dict) else None
    if not isinstance(nodes, list):
        return node
    filled: list[object] = []
    for idx, comment in enumerate(nodes):
        if not isinstance(comment, dict):
            filled.append(comment)
            continue
        copy = dict(comment)
        author = comment.get("author", _MISSING)
        if author is _MISSING:
            body = comment.get("body")
            mine = idx == 0 or (isinstance(body, str) and body.startswith(_REVIEWER_REPLIES))
            copy["author"] = actor_node(REVIEWER if mine else MAINTAINER)
        elif isinstance(author, dict) and "__typename" not in author:
            # An older test's {"login": ...}: "github-actions" stood for the reviewer.
            login = author.get("login")
            copy["author"] = (
                actor_node(REVIEWER) if login == "github-actions"
                else {"__typename": "User", "login": login}
            )
        copy.setdefault("lastEditedAt", None)
        filled.append(copy)
    out = {**node, "comments": {**comments, "nodes": filled}}
    if out.get("isResolved") is True and "resolvedBy" not in out:
        out["resolvedBy"] = actor_node(MAINTAINER)
    return out


def _wrap(mock: MagicMock, convert: Callable[[Any], Any]) -> None:
    """Make *mock* return ``convert(what it would have returned)``."""
    original = mock.side_effect
    items: Iterator[Any] | None = None
    if original is not None and not callable(original) and not isinstance(original, BaseException):
        items = iter(original)

    def effect(*args: Any, **kwargs: Any) -> Any:
        if original is None:
            value = mock.return_value
        elif isinstance(original, BaseException):
            raise original
        elif items is not None:
            value = next(items)
            if isinstance(value, BaseException):
                raise value
        else:
            value = original(*args, **kwargs)
        return convert(value)

    mock.side_effect = effect


def _threads(value: Any) -> Any:
    return [with_authors(n) for n in value] if isinstance(value, list) else value


def _list(value: object) -> list[Any]:
    return value if isinstance(value, list) else []


def _issue_comments(host: MagicMock, pr: object) -> list[CommentRecord]:
    """The pull request's conversation comments as ``get_pr_issue_comments`` gives them.

    From ``get_pr_comments`` when the test gave it (0.3.0's dicts with a
    ``body`` and an ``author``), else from ``get_pr_comment_bodies``, by
    :data:`MAINTAINER`.
    """
    given = host.get_pr_comments
    if given.side_effect is not None or isinstance(given.return_value, list):
        return [
            CommentRecord(body=c["body"], by=written(actor_of(c.get("author"))))
            for c in _list(given(pr)) if isinstance(c, dict) and isinstance(c.get("body"), str)
        ]
    return [
        CommentRecord(body=b, by=written(MAINTAINER))
        for b in _list(host.get_pr_comment_bodies(pr)) if isinstance(b, str)
    ]


def _open_issues(host: MagicMock, labels: Sequence[str]) -> list[IssueRecord]:
    """``list_issues``' open issues as ``list_open_issues`` gives them, by :data:`MAINTAINER`."""
    listed = (
        host.list_issues(state="open", labels=list(labels), limit=1000) if labels
        else host.list_issues(state="open")
    )
    return [
        issue_record(
            i["number"] if isinstance(i.get("number"), int) else 1000 + n,
            str(i.get("title") or ""), str(i.get("body") or ""),
            labels=_labels(i.get("labels")),
        )
        for n, i in enumerate(_list(listed))
        if isinstance(i, dict)
    ]


def _labels(value: object) -> tuple[str, ...]:
    names = []
    for label in _list(value):
        name = label.get("name") if isinstance(label, dict) else label
        if isinstance(name, str):
            names.append(name)
    return tuple(names)


def issue_record(
    number: int, title: str, body: str = "", *, by: Authorship | None = None,
    labels: tuple[str, ...] = (), title_by: Actor | None = None,
) -> IssueRecord:
    by = by if by is not None else written(MAINTAINER)
    return IssueRecord(
        number=number, title=title, body=body, labels=labels, by=by,
        title_by=title_by if title_by is not None else by.author,
    )


def trusted(
    host: MagicMock | None = None,
    *,
    reviewer: Actor = REVIEWER,
    pr_author: Actor = PR_AUTHOR,
    push: bool = True,
) -> MagicMock:
    """*host* (a new ``MagicMock`` by default) wired as the module docstring says."""
    host = host if host is not None else MagicMock()
    if not isinstance(host.get_viewer.return_value, Actor):
        host.get_viewer.return_value = reviewer
    if not isinstance(host.get_pr_meta.return_value, PRMeta):
        host.get_pr_meta.return_value = pr_meta(pr_author)
    if host.get_pr_reviews.side_effect is None:  # not wired yet
        _wrap(host.get_pr_review_threads, _threads)
        host.get_pr_reviews.side_effect = lambda pr: [
            ReviewRecord(body=b, by=written(reviewer))
            for b in _list(host.get_pr_review_bodies(pr)) if isinstance(b, str)
        ]
        host.get_pr_issue_comments.side_effect = lambda pr: _issue_comments(host, pr)
        host.list_open_issues.side_effect = lambda *, labels=(): _open_issues(host, labels)
        host.get_push_permission.return_value = push
    if host.get_permission.side_effect is None:
        def permission(login: str) -> object:
            if isinstance(host.get_permission.return_value, str):
                return DEFAULT  # the test's own value
            return "write" if host.get_push_permission(login) is True else "read"

        host.get_permission.side_effect = permission
    for lister in (host.get_open_prs_for_commit, host.get_open_prs_at_head):
        if lister.side_effect is None and not isinstance(lister.return_value, list):
            lister.return_value = []
    return host
