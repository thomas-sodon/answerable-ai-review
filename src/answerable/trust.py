"""Whom Answerable trusts on a pull request, and for what (security rule S3).

Anything that keeps a finding from being posted, or lets a finding count as
answered without a person, is decided from trusted settings or from what
Answerable itself wrote.  "Answerable wrote it" means the object's author is
the reviewer identity (the account the token belongs to,
:meth:`~answerable.github.GitHubClient.get_viewer`) and nobody else has
edited it since (:meth:`~answerable.identity.Authorship.written_by`).  An
unknown identity, a missing or malformed marker, or an object edited by
someone else takes the strict path.

Two more rules hold for every item that could suppress a finding
(:meth:`TrustContext.can_suppress`): its author must not be the pull
request's author, and the pull request's author must be known.  So the
author of a pull request can never pre-empt a finding by raising it first,
and when the pull request's author is the reviewer identity itself, nothing
already on the pull request suppresses a finding.

Review-level relaxers (later: a verdict carried forward) need more: a
review marker signed with the ``marker_key`` setting
(:meth:`TrustContext.signed_review_marker`).  Without a key they are off.

:func:`find_tampering` lists the reviewer's own objects that someone else
edited, and reviews that hold fewer inline comments or overflow lines than
their marker says they were posted with.  The reviewer's replies on threads
belong to no review with a marker, so a deleted reply is not noticed.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass

from answerable.identity import Actor, Authorship, same_actor
from answerable.markers import REVIEW_MARKER, Marker, mac_matches, parse_marker
from answerable.settings import Settings

# Label on the issues Answerable files when it escalates a disputed finding.
ESCALATION_LABEL = "ai-review"

# Settings that change how a run goes, not what its review says, and the
# marker key itself: left out of the configuration hash in the review marker.
# Every other setting, including any added later, is in it.
_NOT_IN_CONFIG_HASH = frozenset({
    "gh_timeout", "job_summary", "marker_key", "tamper_check", "config_source", "config_path",
    "github_host", "anthropic_base_url", "allow_credentials_in_checkout",
    "require_comment_replies", "max_turns", "max_cost_usd", "session_timeout_minutes",
    "full_review", "review_check_name", "replies_check_name",
    # Where the run writes its exports (answerable.exports).
    "findings_file", "sarif_file", "debug_transcript_dir",
})


def config_digest(settings: Settings, extra: Iterable[tuple[str, str]] = ()) -> str:
    """SHA-256 over the settings that shape a review, and *extra* (name, text) pairs.

    *extra* is for trusted text a later step adds to the prompts, such as
    review instructions.  The marker key is never part of it.
    """
    values = {
        name: value for name, value in sorted(settings.as_dict().items())
        if name not in _NOT_IN_CONFIG_HASH
    }
    payload = json.dumps(
        {"settings": values, "extra": sorted(extra)}, sort_keys=True, separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class TrustContext:
    """Who the reviewer and the pull request's author are, for one pull request.

    Either may be ``None`` (unknown), which makes every check below fail.
    """

    reviewer: Actor | None
    pr_author: Actor | None
    repo: str = ""
    pr: int = 0
    marker_key: str = ""

    def is_reviewer(self, actor: Actor | None) -> bool:
        return same_actor(actor, self.reviewer)

    def is_reviewer_item(self, by: Authorship) -> bool:
        """Whether the reviewer wrote it and nobody else edited it since."""
        return self.reviewer is not None and by.written_by(self.reviewer)

    def can_suppress(self, by: Authorship) -> bool:
        """Whether an item written *by* may keep a finding from being posted.

        Its author and the pull request's author must both be known and
        differ, and nobody but its author may have edited it.
        """
        if by.author is None or self.pr_author is None:
            return False
        if same_actor(by.author, self.pr_author):
            return False
        return not by.edited_by_other()

    def reviewer_may_suppress(self, by: Authorship) -> bool:
        """Whether a reviewer item may keep a finding from being posted
        (:meth:`is_reviewer_item` and :meth:`can_suppress`)."""
        return self.is_reviewer_item(by) and self.can_suppress(by)

    def trusted_marker(self, body: str, by: Authorship, kind: str) -> Marker | None:
        """The last *kind* marker of an object the reviewer wrote and nobody
        else edited; ``None`` for any other object."""
        if not self.is_reviewer_item(by):
            return None
        return parse_marker(body, kind)

    def signed_review_marker(self, body: str, by: Authorship) -> Marker | None:
        """A trusted review marker whose ``mac`` is right for the marker key.

        ``None`` without a key: review-level relaxers are then off.
        """
        marker = self.trusted_marker(body, by, REVIEW_MARKER)
        if marker is None or not self.marker_key:
            return None
        if not mac_matches(self.marker_key, marker, body, repo=self.repo, pr=self.pr):
            return None
        return marker


@dataclass(frozen=True)
class Tampering:
    """Something done to the reviewer's own objects on the pull request.

    ``kind`` is ``edited`` (a review or comment the reviewer wrote was
    edited by someone else), ``comments-deleted`` (a review holds fewer
    inline comments than it was posted with) or ``overflow-deleted`` (fewer
    overflow lines); ``where`` names the object.
    """

    kind: str
    where: str
    detail: str


@dataclass(frozen=True)
class ReviewFacts:
    """What :func:`find_tampering` needs to know about one review."""

    database_id: int
    body: str
    by: Authorship
    comment_count: int | None


def _editor(by: Authorship) -> str:
    return by.editor.login if by.editor is not None else "an unknown account"


def find_tampering(
    ctx: TrustContext,
    reviews: Iterable[ReviewFacts],
    comments: Mapping[str, Authorship],
    count_overflow: Callable[[str], int],
) -> list[Tampering]:
    """Tampering with the reviewer's reviews and comments.

    *comments* maps a name for each comment (``review comment 12``) to its
    authorship;
    *count_overflow* counts the overflow lines a review body holds.  With
    the reviewer unknown nothing can be checked, and nothing is listed.
    """
    if ctx.reviewer is None:
        return []
    found: list[Tampering] = []
    for review in reviews:
        if not ctx.is_reviewer(review.by.author):
            continue
        where = f"review {review.database_id}"
        if review.by.edited and not ctx.is_reviewer(review.by.editor):
            found.append(Tampering("edited", where, f"edited by {_editor(review.by)}"))
            continue
        marker = parse_marker(review.body, REVIEW_MARKER)
        if marker is None:
            continue
        inline = marker.get_int("inline")
        if inline is not None and review.comment_count is not None and review.comment_count < inline:
            found.append(Tampering(
                "comments-deleted", where,
                f"holds {review.comment_count} of the {inline} inline comments it was posted with",
            ))
        overflow = marker.get_int("overflow")
        if overflow is not None:
            shown = count_overflow(review.body)
            if shown < overflow:
                found.append(Tampering(
                    "overflow-deleted", where,
                    f"lists {shown} of the {overflow} overflow findings it was posted with",
                ))
    for where, by in comments.items():
        if ctx.is_reviewer(by.author) and by.edited and not ctx.is_reviewer(by.editor):
            found.append(Tampering("edited", where, f"edited by {_editor(by)}"))
    return found
