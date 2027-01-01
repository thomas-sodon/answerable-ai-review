"""Shared marker phrases for the comment-remediation workflow.

These are the terminal reply phrases a comment-remediation tool posts on
AI review threads to record its verdict on a finding.  ``review.py``
imports from here so the reviewer's detection cannot drift from the
posted wording.  The phrases are a wire contract: downstream consumers
(for example a comment-remediation agent) match them
verbatim, so changing one is a breaking change.  This module also holds
the hidden markers Python writes on what it posts (below).  It
deliberately imports nothing from the package so it cannot be drawn
into an import cycle.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

# Marker phrase posted when a comment-remediation run cannot prove a
# defect.  Imported by ``review.py`` so
# ``PRReviewer._thread_disputes_finding`` can detect disputed findings
# and escalate them to an issue.
_DISAGREEMENT_MARKER = "Could not prove this defect"

# Marker phrase a comment-remediation run posts when it fixes a bug
# locally.  A terminal marker: consumers recognise it so an already-fixed
# thread is never re-examined.  Kept here alongside ``_DISAGREEMENT_MARKER``
# so the posted wording and the reviewer's detection cannot drift.
_FIXED_LOCALLY_MARKER = "Fixed locally with implementation-plan context."

# Opening of the reply the reviewer posts on a resolved review thread whose
# defect is still present, before unresolving the thread.  The reply-coverage
# gate counts no answer given before it, and the reply itself never counts as
# one.
_DEFECT_PERSISTS_MARKER = (
    "This finding was previously resolved, but the defect persists"
)

# Opening of the reply the reviewer posts after it resolves one of its own
# review threads because the fix-check session found the defect gone from the
# current code.  The reviewer resolves first and replies only once that
# succeeds.  A thread that is unresolved again without an answer after this
# reply was reopened by someone who has not said why, so the reply-coverage gate
# treats it as awaiting an answer, and later reviews never resolve it again.
_AUTO_RESOLVED_MARKER = (
    "Resolved automatically: this defect is no longer present"
)

# Openings of the replies the reviewer posts once the fix-check session has read
# a "disputed: <reason>" answer against the code.  Accepted: it has resolved the
# thread, and never resolves it again after someone unresolves it.  Rejected: the
# dispute no longer counts, and the thread awaits another answer.
_DISPUTE_ACCEPTED_MARKER = "Dispute accepted: the current code bears out the reason"
_DISPUTE_REJECTED_MARKER = "Dispute not accepted: the current code contradicts the reason"

# The openings of every reply the reviewer posts on a thread after which no
# earlier answer counts.
_REVIEWER_NOTE_MARKERS = (
    _DEFECT_PERSISTS_MARKER, _AUTO_RESOLVED_MARKER, _DISPUTE_ACCEPTED_MARKER, _DISPUTE_REJECTED_MARKER,
)

# Every terminal verdict phrase a comment-remediation tool can post — bug verdicts
# plus the suggestion / nit / human verdicts.  A line carrying one closes the
# thread (or, on the overflow roll-up, the ``of-<hash>`` finding on that line).
# ``review.py::_parse_overflow_ack`` requires one of these on a handle's line
# rather than counting any handle that merely co-occurs with the roll-up
# sentinel.  Part of the wire contract described in the module docstring:
# downstream consumers match these phrases verbatim, so changing one is a
# breaking change.
_ALL_COMMENT_TERMINAL_MARKERS: tuple[str, ...] = (
    _DISAGREEMENT_MARKER,
    "Could not prove this bug",
    "Fixed automatically",
    _FIXED_LOCALLY_MARKER,
    "Tracked in #",
    "Declined with implementation-plan context.",
    "Answered with implementation-plan context.",
)


# ---------------------------------------------------------------------------
# Hidden markers: facts Python writes on what it posts
# ---------------------------------------------------------------------------
#
# A finding comment ends with a finding marker line; a review body has a
# review marker line just before its footer:
#
#   <!-- answerable:finding v=1 sev=<s> cat=<c> pre=<0|1> [was=<s>] -->
#   <!-- answerable:review v=1 sha=<head> patch=<diff hash> mb=<merge base or ->
#        text=<title and description hash or -> cfg=<settings hash> complete=<0|1> inline=<n> overflow=<m> [end=1]
#        [pre=<handles>] [mac=<hex>] -->
#
# (the review marker is one line).  ``was`` is the severity the review first
# reported, written only when verification changed it; ``end=1`` marks the
# last body a run posted (a review with continuations has it only on the last
# continuation), so a run that stopped part-way leaves none; ``pre`` lists the
# ``of-<hash>`` handles of the body's overflow lines whose findings are all
# pre-existing, comma-separated, written only when there are any.  Markers record facts, never a decision:
# a reader works out what blocks from its own settings.  Only the last marker
# line of an object is read, as ``key=value`` pairs: unknown keys are ignored
# and a missing key takes the strict default.  Cleaned model text never holds
# ``<!--``, so every marker line in an object Answerable wrote is Python's.
# Whether to trust the object at all (who wrote it, who edited it, ``mac``)
# is :mod:`answerable.trust`'s question.  Part of the wire contract.

MARKER_VERSION = "1"
FINDING_MARKER = "finding"
REVIEW_MARKER = "review"
# A value Answerable does not know ("mb=-").
UNKNOWN_VALUE = "-"

# What a key and a value may hold, so a marker can never end its comment early.
_KEY_RE = re.compile(r"[a-z][a-z0-9_]{0,31}")
_VALUE_RE = re.compile(r"[A-Za-z0-9_.,:/+-]{1,512}")
_MARKER_LINE_RE = re.compile(
    r"<!-- answerable:(finding|review)((?: [a-z][a-z0-9_]{0,31}=[A-Za-z0-9_.,:/+-]{1,512})*) -->",
)
_MARKER_START = "<!-- answerable:"


@dataclass(frozen=True)
class Marker:
    """One parsed marker line.

    ``fields`` are its ``key=value`` pairs in written order (unknown keys
    kept, so a ``mac`` covers them); ``start`` is where the line begins in
    the object's body, which a ``mac`` covers everything above.
    """

    kind: str
    fields: tuple[tuple[str, str], ...]
    start: int

    def get(self, key: str) -> str | None:
        for name, value in self.fields:
            if name == key:
                return value
        return None

    def get_int(self, key: str) -> int | None:
        """*key* as a non-negative integer, or ``None``."""
        value = self.get(key)
        if value is None or not value.isascii() or not value.isdigit() or len(value) > 9:
            return None
        return int(value)

    def flag(self, key: str) -> bool | None:
        """*key* as ``0``/``1``, or ``None``."""
        value = self.get(key)
        return {"1": True, "0": False}.get(value or "")

    def signed_text(self) -> str:
        """The fields a ``mac`` covers: every pair but ``mac``, as written."""
        return " ".join(f"{name}={value}" for name, value in self.fields if name != "mac")


def render_marker(kind: str, fields: Sequence[tuple[str, str]]) -> str:
    """The marker line for *kind* with *fields*, starting with ``v``.

    Raises :class:`ValueError` for a key or value the grammar does not allow:
    a marker is built from Python's own facts, never from model text.
    """
    if kind not in (FINDING_MARKER, REVIEW_MARKER):
        raise ValueError(f"unknown marker kind {kind!r}")
    pairs = [("v", MARKER_VERSION), *fields]
    for name, value in pairs:
        if not _KEY_RE.fullmatch(name) or not _VALUE_RE.fullmatch(value):
            raise ValueError(f"marker field {name!r} does not fit the grammar")
    text = " ".join(f"{name}={value}" for name, value in pairs)
    return f"{_MARKER_START}{kind} {text} -->"


def render_signed_marker(
    kind: str, fields: Sequence[tuple[str, str]], *,
    key: str, repo: str, pr: int, body_above: str,
) -> str:
    """:func:`render_marker`, with a ``mac`` last when *key* is set.

    The ``mac`` covers the fields as :meth:`Marker.signed_text` reads them
    back, and *body_above*, the body before the marker line.
    """
    pairs = list(fields)
    if key:
        signed = " ".join(f"{name}={value}" for name, value in [("v", MARKER_VERSION), *pairs])
        pairs.append(("mac", marker_mac(
            key, repo=repo, pr=pr, kind=kind, fields=signed, body_above=body_above,
        )))
    return render_marker(kind, pairs)


@dataclass(frozen=True)
class ReviewStamp:
    """What a review marker records about the run that posted the review.

    ``sha`` is the head commit reviewed, ``patch`` the :func:`diff_hash` of
    the full diff, ``merge_base`` the merge base, ``text`` the
    :func:`text_hash` of the title and description every session of the run
    that was shown them saw, ``cfg`` the configuration
    hash (:func:`answerable.trust.config_digest`); each is
    :data:`UNKNOWN_VALUE` when not known.  ``complete`` says the whole diff
    was reviewed and every pass finished; ``tracked`` that the run left
    findings out because open issues track them, which holds only while
    those issues stay open; ``capped`` that it left new findings out past
    ``max_findings``, which a later full review of the same diff posts.
    With ``key`` the marker is signed for ``repo`` and ``pr``.
    """

    sha: str = UNKNOWN_VALUE
    patch: str = UNKNOWN_VALUE
    merge_base: str = UNKNOWN_VALUE
    text: str = UNKNOWN_VALUE
    cfg: str = UNKNOWN_VALUE
    complete: bool = False
    repo: str = ""
    pr: int = 0
    key: str = ""
    tracked: bool = False
    capped: bool = False

    def line(
        self, *, inline: int, overflow: int, body_above: str, pre: Iterable[str] = (),
        end: bool = False,
    ) -> str:
        """The marker line for a body holding *inline* comments and *overflow* lines.

        *pre* are the handles of the body's overflow lines whose findings
        are all pre-existing (:func:`pre_handles_value`).  *end* says the
        body is the last one of its run (``end=1``).
        """
        def fact(value: str) -> str:
            return value if _FACT_RE.fullmatch(value or "") else UNKNOWN_VALUE

        fields: list[tuple[str, str]] = [
            ("sha", fact(self.sha)),
            ("patch", fact(self.patch)),
            ("mb", fact(self.merge_base)),
            ("text", fact(self.text)),
            ("cfg", fact(self.cfg)),
            ("complete", "1" if self.complete else "0"),
            ("tracked", "1" if self.tracked else "0"),
            ("capped", "1" if self.capped else "0"),
            ("inline", str(max(0, min(inline, _MAX_COUNT)))),
            ("overflow", str(max(0, min(overflow, _MAX_COUNT)))),
        ]
        if end:
            fields.append(("end", "1"))
        handles = pre_handles_value(pre)
        if handles:
            fields.append(("pre", handles))
        return render_signed_marker(
            REVIEW_MARKER, fields, key=self.key, repo=self.repo, pr=self.pr,
            body_above=body_above,
        )


# A recorded fact: a hex digest or commit ID.  Anything else is recorded as unknown.
_FACT_RE = re.compile(r"[0-9a-f]{7,64}")
_MAX_COUNT = 999_999_999
# An overflow line's handle, as the review marker's ``pre`` list holds it.
_HANDLE_RE = re.compile(r"of-[0-9a-f]{8}")
# Most handles one ``pre`` list holds (a value is at most 512 characters); a
# pre-existing finding past it is read as blocking, the strict side.  The
# review never puts more such lines in one body (answerable.bodies).
MAX_PRE_HANDLES = 42


def pre_handles_value(handles: Iterable[str]) -> str:
    """The ``pre`` value for *handles*: sorted, deduplicated, at most
    :data:`MAX_PRE_HANDLES`, anything but an ``of-<hash>`` handle dropped;
    ``""`` when none is left."""
    kept = sorted({h for h in handles if isinstance(h, str) and _HANDLE_RE.fullmatch(h)})
    return ",".join(kept[:MAX_PRE_HANDLES])


def pre_handles(marker: Marker | None) -> frozenset[str]:
    """The handles a review *marker*'s ``pre`` list names (none without one)."""
    value = marker.get("pre") if marker is not None else None
    if not value:
        return frozenset()
    return frozenset(h for h in value.split(",") if _HANDLE_RE.fullmatch(h))


def finding_marker(
    severity: str, category: str = "other", pre_existing: bool = False, reported: str = "", away: int = 0,
) -> str:
    """The marker line that ends a finding comment.

    *reported* is the severity the review first reported; it is written
    (``was``) only when it differs from *severity*.  *away* is how many lines
    below the comment's line the finding's own line is (negative: above),
    written only when the comment could not be placed on it.
    """
    fields = [
        ("sev", severity if _VALUE_RE.fullmatch(severity or "") else "suggestion"),
        ("cat", category if _VALUE_RE.fullmatch(category or "") else "other"),
        ("pre", "1" if pre_existing else "0"),
    ]
    if reported and reported != severity and _VALUE_RE.fullmatch(reported):
        fields.append(("was", reported))
    if away:
        fields.append(("away", str(away)))
    return render_marker(FINDING_MARKER, fields)


def parse_marker(body: object, kind: str) -> Marker | None:
    """The last *kind* marker line in *body*, or ``None``.

    Tolerant: tokens that are not ``key=value`` are skipped.  A marker of
    another version, or none, is ``None``.
    """
    if not isinstance(body, str) or _MARKER_START not in body:
        return None
    prefix = f"{_MARKER_START}{kind}"
    found: tuple[int, str] | None = None
    offset = 0
    for line in body.splitlines(keepends=True):
        text = line.strip()
        if text.startswith(prefix) and text.endswith("-->") and (
            len(text) == len(prefix) + 4 or text[len(prefix)] == " "
        ):
            found = (offset + line.index(text[0]), text[len(prefix):-3])
        offset += len(line)
    if found is None:
        return None
    start, inner = found
    fields: list[tuple[str, str]] = []
    for token in inner.split():
        name, sep, value = token.partition("=")
        if sep and _KEY_RE.fullmatch(name) and value:
            fields.append((name, value))
    marker = Marker(kind=kind, fields=tuple(fields), start=start)
    if marker.get("v") != MARKER_VERSION:
        return None
    return marker


def has_marker(body: object, kind: str) -> bool:
    """Whether *body* holds a *kind* marker line, of any version.

    Model text never holds ``<!--`` once cleaned, so in a body Answerable
    posted such a line is Python's.
    """
    if not isinstance(body, str) or _MARKER_START not in body:
        return False
    prefix = f"{_MARKER_START}{kind}"
    for line in body.splitlines():
        text = line.strip()
        if text.startswith(prefix) and text.endswith("-->") and (
            len(text) == len(prefix) + 4 or text[len(prefix)] == " "
        ):
            return True
    return False


def strip_markers(body: str) -> str:
    """*body* without its well-formed marker lines, for the last check before posting."""
    return _MARKER_LINE_RE.sub("", body)


# The line git writes in a file's header with the blob IDs, and the mode.
_INDEX_LINE_RE = re.compile(r"index [0-9a-f]{7,64}\.\.[0-9a-f]{7,64}(?: [0-7]{6})?")


def text_hash(title: object, body: object) -> str:
    """SHA-256 of a pull request's *title* and *body*; :data:`UNKNOWN_VALUE`
    when either is not text."""
    if not isinstance(title, str) or not isinstance(body, str):
        return UNKNOWN_VALUE
    return hashlib.sha256(json.dumps([title, body]).encode()).hexdigest()


def diff_hash(diff: str) -> str:
    """SHA-256 of *diff* without its ``index`` lines.

    Paths, hunk headers, context and changed lines all count; the blob IDs
    on ``index`` lines are left out.  Lines end only at ``\\n``, as git's
    do: a carriage return, form feed or line separator is part of a line.
    Only a file header's ``index`` line is left out, one between its
    ``diff --git`` line and its first hunk, never a line inside a hunk.
    """
    lines = diff.split("\n")
    if lines[-1] == "":
        lines.pop()
    kept: list[str] = []
    in_header = False
    for line in lines:
        if line.startswith("diff --git "):
            in_header = True
        elif line.startswith("@@"):
            in_header = False
        elif in_header and _INDEX_LINE_RE.fullmatch(line):
            continue
        kept.append(line)
    return hashlib.sha256("\n".join(kept).encode("utf-8", "surrogatepass")).hexdigest()


def _body_digest(body_above: str) -> str:
    text = body_above.replace("\r\n", "\n").rstrip()
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def marker_mac(
    key: str, *, repo: str, pr: int, kind: str, fields: str, body_above: str,
) -> str:
    """HMAC-SHA256 of ``repo|pr|kind|fields|sha256(body above the marker)``.

    *fields* is :meth:`Marker.signed_text`; *repo* is compared lowercased.
    """
    message = "|".join((repo.lower(), str(pr), kind, fields, _body_digest(body_above)))
    return hmac.new(key.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).hexdigest()


def mac_matches(key: str, marker: Marker, body: str, *, repo: str, pr: int) -> bool:
    """Whether *marker* in *body* carries the right ``mac`` for *key*."""
    given = marker.get("mac")
    if not key or not given:
        return False
    expected = marker_mac(
        key, repo=repo, pr=pr, kind=marker.kind, fields=marker.signed_text(),
        body_above=body[: marker.start],
    )
    return hmac.compare_digest(given, expected)


# The longest review marker line: the room a review body keeps for it.
MAX_REVIEW_MARKER_BYTES = len(ReviewStamp(
    sha="f" * 64, patch="f" * 64, merge_base="f" * 64, text="f" * 64, cfg="f" * 64, complete=True, key="k",
).line(
    inline=_MAX_COUNT, overflow=_MAX_COUNT, body_above="",
    pre=[f"of-{n:08x}" for n in range(MAX_PRE_HANDLES)], end=True,
))
