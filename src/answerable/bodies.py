"""Fit what Answerable posts within GitHub's body limit.

GitHub refuses a comment or review body over 65,536 characters, and accounts
disagree on how it counts them.  A UTF-8 byte is never less than one
character in any count, so every body is fitted to :data:`MAX_BODY_BYTES`
UTF-8 bytes.

Only model-written text is clipped: the summary first, then descriptions,
then titles.  Markers, sentinels, handles and the footer never are.  A cut is
cleaned again, so it cannot leave a code span or fence open.  Overflow
findings that still do not fit go into continuation review bodies, each with
its own sentinel pair; findings that share a handle stay in one body, because
the reply-coverage gate merges bodies by handle.  No body holds more
pre-existing lines than its review marker's ``pre`` list can name
(:data:`~answerable.markers.MAX_PRE_HANDLES`): the rest go into
continuations too, so the replies check reads each as pre-existing, as the
review check does.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

from answerable.github import GitHubError, refusal_detail
from answerable.markers import MAX_PRE_HANDLES

MAX_BODY_BYTES = 65_536

# clean(text, one_line) -> cleaned text
Clean = Callable[[str, bool], str]

_TOO_LONG_RE = re.compile(r"too long|maximum is \d+ characters", re.IGNORECASE)
_LINE_CLIPPED = " …"
_BLOCK_CLIPPED = "\n\n*(clipped)*"


def utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def clip_chars(text: str, limit: int | None, clean: Clean, *, one_line: bool) -> str:
    """Cleaned *text* cut to about *limit* characters (``None`` = no limit)."""
    if limit is None or len(text) <= limit:
        return text
    if limit <= 0:
        return ""
    cut = clean(text[:limit].rstrip(), one_line)
    return cut + (_LINE_CLIPPED if one_line else _BLOCK_CLIPPED)


def clip_bytes(text: str, max_bytes: int, clean: Clean, *, one_line: bool = False) -> str:
    """Cleaned *text* within *max_bytes* UTF-8 bytes, note included."""
    if utf8_len(text) <= max_bytes:
        return text
    note = _LINE_CLIPPED if one_line else _BLOCK_CLIPPED
    budget = max_bytes - utf8_len(note)
    while budget > 0:
        cut = text.encode("utf-8")[:budget].decode("utf-8", errors="ignore").rstrip()
        candidate = clean(cut, one_line) + note if cut else ""
        if utf8_len(candidate) <= max_bytes:
            return candidate
        budget -= max(16, utf8_len(candidate) - max_bytes)
    return ""


@dataclass(frozen=True)
class OverflowItem:
    """One overflow line: Python-built *head*, then model-written title and description.

    *key* is the handle that merges it with other bodies' lines.  *pre* is
    its own handle when the review marker's ``pre`` list is to name it (its
    findings are all pre-existing), else ``""``.
    """

    key: str
    head: str
    title: str
    description: str
    pre: str = ""

    def render(self, title_chars: int | None, desc_chars: int | None, clean: Clean) -> str:
        title = clip_chars(self.title, title_chars, clean, one_line=True)
        description = clip_chars(self.description, desc_chars, clean, one_line=True)
        return f"{self.head}{title}: {description}"


@dataclass(frozen=True)
class ReviewBodyParts:
    """The pieces of a review body, Python-built except where noted.

    *summary* is cleaned model text; *overflow_open* runs from the blank line
    before the overflow header to the opening sentinel, *overflow_close* from
    the closing sentinel to the end of the answer hint; *filtered* are whole
    lines whose titles are cleaned; *footer* starts with its blank line.
    *coverage* is the "Not reviewed" note (:func:`answerable.scope.coverage_note`),
    which starts with its blank line, or ``""``; it is never cut.
    """

    summary: str
    overflow: tuple[OverflowItem, ...]
    overflow_open: str
    overflow_close: str
    filtered_heading: str
    filtered: tuple[str, ...]
    footer: str
    coverage: str = ""


# (summary bytes, description chars, title chars, filtered lines) per step.
_LEVELS: tuple[tuple[int | None, int | None, int | None, int | None], ...] = (
    (None, None, None, None),
    (16_384, 1_000, 300, 50),
    (4_096, 300, 200, 20),
    (1_024, 100, 120, 5),
    (256, 0, 80, 0),
)


def _overflow_block(parts: ReviewBodyParts, lines: list[str]) -> str:
    return parts.overflow_open + "\n" + "\n".join(lines) + "\n" + parts.overflow_close


def _filtered_block(parts: ReviewBodyParts, limit: int | None) -> str:
    lines = list(parts.filtered)
    if limit is not None and len(lines) > limit:
        hidden = len(lines) - limit
        lines = [*lines[:limit], f"- and {hidden} more"]
    return parts.filtered_heading + "\n" + "\n".join(lines)


def _main_body(
    parts: ReviewBodyParts, summary: str, lines: list[str], filtered_limit: int | None,
    continuation: str = "",
) -> str:
    sections = [summary] if summary else []
    if lines:
        sections.append(_overflow_block(parts, lines))
    if parts.filtered:
        sections.append(_filtered_block(parts, filtered_limit))
    if parts.coverage:
        sections.append(parts.coverage)
    if continuation:
        sections.append(continuation)
    sections.append(parts.footer)
    return "\n".join(sections).lstrip("\n")


_CONTINUED_NOTE = (
    "\n\n*More findings that could not be placed inline are listed in the"
    " reviews that follow.*"
)
_CONTINUATION_HEAD = (
    "*Answerable review, continued: more findings that could not be placed inline.*"
)


def continuation_body(parts: ReviewBodyParts, lines: list[str]) -> str:
    """A review body holding only overflow *lines*, with its own sentinel pair."""
    return "\n".join([_CONTINUATION_HEAD, _overflow_block(parts, lines), parts.footer])


@dataclass(frozen=True)
class FittedReview:
    """The review body, and the overflow lines of each continuation body."""

    main: str
    continuations: tuple[tuple[str, ...], ...] = ()


# What a split review shows: the summary, overflow and filtered lines a body
# can hold however many findings there are.
_SPLIT_LEVEL = (4_096, 1_000, 300, 20)


def fit_review_bodies(
    parts: ReviewBodyParts, clean: Clean, *, max_bytes: int = MAX_BODY_BYTES,
) -> FittedReview:
    """The review body within *max_bytes*, and continuations for what it cannot hold.

    Model text is clipped step by step until one body fits.  If even the
    last step does not fit, or the overflow lines name more pre-existing
    handles than one marker's ``pre`` list holds (:data:`MAX_PRE_HANDLES`),
    they are split across bodies.
    """
    if len({item.pre for item in parts.overflow if item.pre}) > MAX_PRE_HANDLES:
        return _split(parts, clean, max_bytes)
    for summary_bytes, desc_chars, title_chars, filtered_limit in _LEVELS:
        if _surely_too_big(parts, title_chars, desc_chars, max_bytes):
            continue
        summary = (
            parts.summary if summary_bytes is None
            else clip_bytes(parts.summary, summary_bytes, clean)
        )
        lines = [item.render(title_chars, desc_chars, clean) for item in parts.overflow]
        body = _main_body(parts, summary, lines, filtered_limit)
        if utf8_len(body) <= max_bytes:
            return FittedReview(body)
    return _split(parts, clean, max_bytes)


def _surely_too_big(
    parts: ReviewBodyParts, title_chars: int | None, desc_chars: int | None, max_bytes: int,
) -> bool:
    """Whether the overflow lines alone, at these limits, are far past *max_bytes*.

    A quick estimate from lengths, to skip steps without rendering them; the
    texts are cleaned already, so cutting and cleaning them again changes
    their length by little.
    """
    total = 0
    for item in parts.overflow:
        title = len(item.title) if title_chars is None else min(len(item.title), title_chars)
        desc = len(item.description) if desc_chars is None else min(len(item.description), desc_chars)
        total += utf8_len(item.head) + title + desc + 3
    return total * 0.9 > max_bytes


def _groups(parts: ReviewBodyParts) -> list[list[OverflowItem]]:
    """The overflow items by merge key, in the order the keys first appear."""
    by_key: dict[str, list[OverflowItem]] = {}
    for item in parts.overflow:
        by_key.setdefault(item.key, []).append(item)
    return list(by_key.values())


def _split(parts: ReviewBodyParts, clean: Clean, max_bytes: int) -> FittedReview:
    summary_bytes, desc_chars, title_chars, filtered_limit = _SPLIT_LEVEL
    summary = clip_bytes(parts.summary, summary_bytes, clean)
    main_fixed = utf8_len(_main_body(parts, summary, [], filtered_limit, _CONTINUED_NOTE))
    # The overflow block adds its open and close lines to an empty main body.
    main_fixed += utf8_len(_overflow_block(parts, [])) + 1
    if main_fixed > max_bytes:
        summary = ""
        filtered_limit = 0
        main_fixed = utf8_len(_main_body(parts, "", [], 0, _CONTINUED_NOTE))
        main_fixed += utf8_len(_overflow_block(parts, [])) + 1
    budgets = [max_bytes - main_fixed]
    part_budget = max_bytes - utf8_len(continuation_body(parts, []))
    bodies: list[list[str]] = [[]]
    used = [0]
    pres: list[set[str]] = [set()]
    for group in _groups(parts):
        lines = [item.render(title_chars, desc_chars, clean) for item in group]
        for piece, piece_pre in _pieces(lines, [item.pre for item in group], part_budget):
            size = sum(utf8_len(line) + 1 for line in piece)
            fits = (
                used[-1] + size <= budgets[-1]
                and len(pres[-1] | piece_pre) <= MAX_PRE_HANDLES
            )
            if fits or (not bodies[-1] and len(bodies) > 1):
                bodies[-1].extend(piece)
                used[-1] += size
                pres[-1] |= piece_pre
            else:
                bodies.append(list(piece))
                used.append(size)
                budgets.append(part_budget)
                pres.append(set(piece_pre))
    first, rest = bodies[0], bodies[1:]
    main = _main_body(parts, summary, first, filtered_limit, _CONTINUED_NOTE if rest else "")
    return FittedReview(main, tuple(tuple(lines) for lines in rest))


def _pieces(lines: list[str], pre: list[str], budget: int) -> list[tuple[list[str], set[str]]]:
    """*lines* in order, in pieces of at most *budget* UTF-8 bytes (a newline
    counted per line) and :data:`MAX_PRE_HANDLES` distinct *pre* handles
    (``pre[i]`` is ``lines[i]``'s, or ``""``), each with the handles it holds."""
    pieces: list[tuple[list[str], set[str]]] = [([], set())]
    used = 0
    for line, handle in zip(lines, pre, strict=True):
        size = utf8_len(line) + 1
        piece, handles = pieces[-1]
        more_pre = bool(handle) and handle not in handles and len(handles) >= MAX_PRE_HANDLES
        if piece and (used + size > budget or more_pre):
            pieces.append(([], set()))
            used = 0
            piece, handles = pieces[-1]
        piece.append(line)
        if handle:
            handles.add(handle)
        used += size
    return pieces


def pack_lines(lines: list[str], budget: int) -> list[list[str]]:
    """*lines* in order, in pieces of at most *budget* UTF-8 bytes (a newline
    counted per line); one piece unless they are too many for one."""
    return [piece for piece, _ in _pieces(lines, [""] * len(lines), budget)]


def continuation_bodies(
    parts: ReviewBodyParts, lines: list[str], *, max_bytes: int = MAX_BODY_BYTES,
) -> list[str]:
    """Continuation bodies for *lines*, each within *max_bytes*.

    Each holds some of *lines*, so none names more pre-existing handles than
    the body *lines* came from.
    """
    budget = max_bytes - utf8_len(continuation_body(parts, []))
    return [continuation_body(parts, piece) for piece in pack_lines(lines, budget) if piece]


def refused_too_long(exc: GitHubError) -> bool:
    """Whether GitHub refused a post (HTTP 422) because a body is too long."""
    detail = refusal_detail(exc)
    return detail is not None and _TOO_LONG_RE.search(detail) is not None


def fit_text(text: str, clean: Clean, *, max_bytes: int = MAX_BODY_BYTES) -> str:
    """A comment, reply or issue body within *max_bytes*, clipped at the end."""
    return clip_bytes(text, max_bytes, clean)
