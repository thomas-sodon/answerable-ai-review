"""When review mode skips a pull request without reviewing it.

Each rule is off by default and comes only from trusted settings (flags, the
environment, the default branch's settings file).  A skipped run starts no
Claude session, posts nothing and exits 0 with result ``skipped``; the
replies check is never skipped.  The rules, in the order they are checked:

- ``skip_drafts``: the pull request is a draft;
- ``base_branches``: its base branch matches none of these globs;
- ``require_labels``: it has none of these labels;
- ``skip_labels``: it has one of these labels;
- ``skip_authors``: its author, and every commit's author and committer as
  GitHub links them to accounts, are all listed, and every commit's
  signature is verified.  A commit's author is whatever email it was
  written with, so an unverified commit, or one GitHub links to no
  account, never counts as listed.

A skip leaves a passing check on the head commit.  The workflow must run
again when the condition ends, so each skip names the ``pull_request`` event
types it needs (:attr:`Skip.event_types`).  Anything that cannot be read or
told (an unknown author, too many commits to list) means no skip.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from answerable.github import CommitRecord, PRMeta
from answerable.identity import Actor
from answerable.settings import Settings, login_actor

SKIP_SETTINGS: tuple[str, ...] = (
    "skip_drafts", "base_branches", "require_labels", "skip_labels", "skip_authors",
)


@dataclass(frozen=True)
class Skip:
    """Why a review was skipped.

    ``reason`` is a fixed word (the ``skipped-reason`` output); ``message``
    is plain text naming settings only, never text from the pull request.
    """

    reason: str
    message: str
    event_types: tuple[str, ...] = ()


_RULES: dict[str, tuple[str, tuple[str, ...], str]] = {
    "draft": (
        "the pull request is a draft (skip-drafts)", ("ready_for_review",),
        "once it is marked ready for review",
    ),
    "base-branch": (
        "its base branch matches none of base-branches", ("edited",),
        "if it is retargeted to another base branch",
    ),
    "missing-label": (
        "it has none of the labels in require-labels", ("labeled", "unlabeled"),
        "when one of them is added",
    ),
    "label": (
        "it has a label listed in skip-labels", ("labeled", "unlabeled"),
        "when that label is removed",
    ),
    "author": (
        "its author and every commit's author and committer are listed in skip-authors, "
        "and every commit is verified", (),
        "",
    ),
}


def _skip(reason: str) -> Skip:
    what, types, when = _RULES[reason]
    message = f"The review was skipped: {what}."
    if types:
        message += (
            f" Add {' and '.join(types)} to the types of the workflow's pull_request "
            f"trigger, so the pull request is reviewed {when}."
        )
    else:
        message += " A commit by anyone else makes the next run review it."
    return Skip(reason, message, types)


def skip_rules_set(settings: Settings) -> bool:
    """Whether any skip rule is on."""
    return settings.get_bool("skip_drafts") or any(
        settings.get_list(name) for name in SKIP_SETTINGS if name != "skip_drafts"
    )


def branch_glob(pattern: str) -> re.Pattern[str]:
    """A regex that fully matches the branch names *pattern* names.

    ``*`` and ``?`` stay within one ``/``-separated part, ``**`` crosses
    them; everything else, and case, is literal.
    """
    out: list[str] = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out), re.DOTALL)


def _labels(names: Iterable[str]) -> set[str]:
    return {name.strip().casefold() for name in names if isinstance(name, str) and name.strip()}


def _listed(actor: Actor | None, allowed: set[tuple[bool, str]]) -> bool:
    return actor is not None and actor.key in allowed


def authors_skip(
    settings: Settings, meta: PRMeta, commits: list[CommitRecord] | None,
) -> bool:
    """Whether the ``skip_authors`` rule holds for *meta* and *commits* (``None``: unknown)."""
    allowed = {actor.key for login in settings.get_list("skip_authors") if (actor := login_actor(login))}
    if not allowed or not _listed(meta.author, allowed):
        return False
    if not isinstance(commits, list) or not commits:
        return False
    return all(
        isinstance(c, CommitRecord) and c.verified
        and _listed(c.author, allowed) and _listed(c.committer, allowed)
        for c in commits
    )


def decide_skip(
    settings: Settings,
    meta: PRMeta,
    commits: Callable[[], list[CommitRecord] | None],
) -> Skip | None:
    """The first skip rule that holds for the pull request *meta*, or ``None``.

    *commits* is called only for ``skip_authors``, after every other rule;
    it returns ``None`` when the commits cannot be read.
    """
    if not isinstance(meta, PRMeta):
        return None
    if settings.get_bool("skip_drafts") and meta.is_draft is True:
        return _skip("draft")
    bases = settings.get_list("base_branches")
    if bases and meta.base_ref and not any(branch_glob(b).fullmatch(meta.base_ref) for b in bases):
        return _skip("base-branch")
    labels = _labels(meta.labels)
    required = _labels(settings.get_list("require_labels"))
    if required and not labels & required:
        return _skip("missing-label")
    if labels & _labels(settings.get_list("skip_labels")):
        return _skip("label")
    if settings.get_list("skip_authors") and authors_skip(settings, meta, commits()):
        return _skip("author")
    return None
