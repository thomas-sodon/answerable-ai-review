"""AI code review for pull requests — posts inline comments via GitHub API."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import secrets
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from answerable.github import GitHubClient, GitHubError
from answerable.markers import (
    _ALL_COMMENT_TERMINAL_MARKERS,
    _AUTO_RESOLVED_MARKER,
    _DEFECT_PERSISTS_MARKER,
    _DISAGREEMENT_MARKER,
    _DISPUTE_ACCEPTED_MARKER,
    _DISPUTE_REJECTED_MARKER,
    _REVIEWER_NOTE_MARKERS,
)
from answerable.prompt import (
    CODE_REVIEW_PROMPT,
    DEDUPE_FINDINGS_PROMPT,
    FIX_CHECK_PROMPT,
    VERIFY_FINDINGS_PROMPT,
)
from answerable.sdk import (
    REVIEW_EFFORT,
    REVIEW_MODEL,
    DisallowedToolError,
    QueryOptions,
    RunStats,
    query,
)
from answerable.shard import (
    ShardPlan,
    Unreviewed,
    file_name,
    is_noise_chunk,
    omitted_note,
    plan_shards,
    shard_header,
    split_file_chunks,
    unreviewed_note,
)

if TYPE_CHECKING:
    from answerable.github import CodeHost

logger = logging.getLogger("answerable")

# Label on every issue the reviewer opens, and the one an issue needs before it
# can hold a finding back (:meth:`PRReviewer._find_matching_issue`).  GitHub
# lets only people with push access label a new issue.
_ISSUE_LABEL = "ai-review"
_ISSUE_TITLE_PREFIX = "AI Review:"

# Most open issues with that label read per run.  ``gh issue list`` stops at 30
# unless told otherwise.
_ISSUE_LIMIT = 1_000

# Repository permissions that let someone answer a finding.  GitHub reports the
# base role, so "maintain" and custom roles built on write read as "write".
_WRITE_PERMISSIONS = frozenset({"admin", "write"})

# Ends the reviewer's "Tracked in #12" reply on a thread whose finding it opened
# an issue for (:meth:`PRReviewer._handle_disagreements`).
_ESCALATION_NOTE = (
    "this finding was disputed on the thread and raised again on a later review, "
    "so it is now tracked as an issue."
)

# Author of a reply the reviewer has just posted, whose login it doesn't know: a
# nameless bot, so that no list of trusted bots can hold it.
_REVIEWER_LOGIN = "[bot]"

# Filler words stripped from finding titles before fuzzy duplicate detection.
# Drops only meta-vocabulary (articles, prepositions, review filler), never
# domain nouns/verbs, so semantically distinct defects keep disjoint token sets.
# Substantive defect nouns (``error``, ``warning``, ``problem``, ``issue``,
# ``unnecessary``) are intentionally preserved — they are domain-meaningful and
# stripping them degrades short titles like "Missing error handling" below the
# :data:`_FUZZY_MIN_SIGNIFICANT_TOKENS` floor, preventing pairs that should
# match (e.g. "No error handling") from ever fuzzy-matching.
_TITLE_STOPWORDS = frozenset({
    "a", "an", "the", "is", "are", "was", "of", "in", "on", "to", "for",
    "with", "and", "or",
    "detected", "found", "missing", "potential", "possible",
})

# Extracts the first ``**...**`` bold block from a comment body. ``DOTALL`` so
# titles that wrap onto a second line are still captured in one piece.
_THREAD_TITLE_RE = re.compile(r"\*\*(.+?)\*\*", re.DOTALL)

# Budget for the existing-feedback context sent to the dedupe session: each
# item's text is clipped to the per-item limit, and items past the total are
# omitted (oldest kept first, matching GitHub's chronological order).
_DEDUPE_ITEM_CHARS = 2_000
_DEDUPE_TOTAL_CHARS = 60_000

# What the fix-check session may say of a thread; the last two only of one that
# someone disputes.
_FIX_VERDICTS = ("fixed", "present", "unsure", "dispute_right", "dispute_wrong")

# Longest reply whose dispute the fix-check session judges: never a part of one.
_DISPUTE_CHARS = 6_000

# Most characters of the fix-check session's reason quoted in the reply posted
# when a thread is resolved automatically.
_FIX_REASON_CHARS = 1_000

# Overlap-coefficient threshold for treating two normalized titles as the
# same finding (|A ∩ B| / min(|A|, |B|) >= threshold).
_FUZZY_THRESHOLD = 0.6

# Minimum number of significant tokens on each side required to attempt a
# fuzzy match — guards against single-token titles like "Leak" swallowing
# unrelated findings like "Memory leak".
_FUZZY_MIN_SIGNIFICANT_TOKENS = 2


def _normalize_title(title: str) -> frozenset[str]:
    """Return the set of significant lowercase tokens in *title*."""
    lowered = title.lower()
    cleaned = re.sub(r"[^a-z0-9]+", " ", lowered)
    return frozenset(
        token
        for token in cleaned.split()
        if len(token) >= 2 and token not in _TITLE_STOPWORDS
    )


# Words dropped by :func:`_title_key`.  Short on purpose: "missing", "in" and
# the rest can tell two defects apart.
_TITLE_FILLER = frozenset({
    "a", "an", "the", "is", "are", "was",
    "detected", "found", "potential", "possible",
})

# A word, a run of symbols that can carry meaning ("<", "<=", "*", "[]"), or a
# leading minus ("-1", "--force").  Quotes, dashes and sentence punctuation are
# left out, so "`foo()`" equals "foo" and "Off-by-one" equals "Off by one".
_TITLE_TOKEN_RE = re.compile(
    r"\w+|(?<!\w)-(?=\w)|[^\w\s`'\".,:;()\u2018\u2019\u201c\u201d\u2026\u2013\u2014-]+",
)

# Two findings with one title further apart than this, in lines, are taken for
# two defects ("Unused import" at lines 10 and 200).
_SAME_PLACE_LINES = 20


def _title_key(title: str) -> tuple[str, ...]:
    """Return what *title* says, in order, without filler words or punctuation.

    Two titles with the same key name the same finding.  Unlike
    :func:`_normalize_title`, whose token set feeds
    :func:`_legacy_overflow_fingerprint` and so can't change, it keeps the
    words, the symbols and the order that tell two findings apart.
    """
    return tuple(t for t in _TITLE_TOKEN_RE.findall(title.lower()) if t not in _TITLE_FILLER)


# Stable delimiter pair wrapping the overflow-findings list in the review body.
# Overflow findings have no inline thread, so downstream consumers (for example
# a comment-remediation agent) parse the finding lines out of
# the body between these sentinels.  The pair and the ``of-`` fingerprint scheme
# below are a wire contract those consumers match verbatim, so changing either
# is a breaking change.
_OVERFLOW_SENTINEL_OPEN = "<!-- answerable:overflow -->"
_OVERFLOW_SENTINEL_CLOSE = "<!-- /answerable:overflow -->"

# Header the overflow list is rendered under (see :meth:`_build_review_payload`).
# Predates the sentinel pair; the read-side parser falls back to it so an
# interrupted upgrade that left a body with the header but no sentinels is still
# parsed.  Part of the same wire contract as the sentinel pair.
_OVERFLOW_LEGACY_HEADER = "**Additional findings** (could not be placed inline):"

# Roll-up acknowledgement comment header.  An overflow finding has no inline
# thread to reply to, so a comment-remediation tool records closure as
# ``of-<hash> — <verdict>`` lines under this sentinel on one PR comment.  A
# fingerprint listed there is treated as answered by the reply-coverage gate.
# Part of the same wire contract: downstream consumers match it verbatim.
_OVERFLOW_ACK_SENTINEL = "<!-- answerable:overflow-ack -->"

# A fix stated in plain words, as a person or an agent answers a finding without
# knowing the remediation tool's phrases: "fixed in 1a2b3c4", "addressed by #42".
# Counted on a roll-up line just like :data:`_ALL_COMMENT_TERMINAL_MARKERS`, but
# only where the answer starts: the line opens with its handle
# (:data:`_ANSWER_PREFIX_RE`) and the fix comes right after it, past at most one
# bracketed aside and one separator (:data:`_ANSWER_START_RE`).  It must name
# what fixed it, a commit (with at least one digit) or a #PR, so a bare "fixed"
# is not one.  Only fixes: a dispute or an issue takes the words it takes on a
# thread (:data:`_DISPUTED_RE`, :data:`_TRACKED_RE`).
_PLAIN_VERDICT_RE = re.compile(
    # Words may be split by emphasis ("**Fixed** in"), and the reference may be
    # code or a link ("`8c7464d`", "[8c7464d](https://...)", "[#42](...)").
    r"(?:fixed|addressed|resolved)[*_]*\s+[*_]*(?:in|by)\s+"
    r"(?:(?:commit|pr|pull\s+request)\s+)?[`\[*_]*"
    r"(?:(?=[0-9a-f]*[0-9])[0-9a-f]{7,40}\b|#[0-9]+\b)",
    re.IGNORECASE,
)

# What may come before a line's first handle for a plain verdict to count: a list
# marker or a ticked checkbox (an unticked "- [ ]" is a to-do, not an answer),
# "Re" or "Re:", and markup.  So a sentence that leads up to
# the handle ("Was of-1a2b3c4d fixed in 1a2b3c4?", "Maybe of-1a2b3c4d fixed by #42")
# is discussion, not an answer.  Each run of spaces or markup belongs to one
# part only, so no two parts can share it: a long run can't make the match
# backtrack through every way of splitting it.
_ANSWER_PREFIX_RE = re.compile(
    r"(?:[-*+\u2022]\s*|\d+[.)]\s*)?(?:\[[xX]\]\s*)?(?:[*_`\[]+\s*)?(?:re\b:?\s*(?:[*_`\[]+\s*)?)?",
    re.IGNORECASE,
)

# What may sit between a handle and the start of its answer: more handles listed
# with it ("of-1a2b3c4d, of-5e6f7a8b — fixed in ...": only the first is counted,
# as with the tool's phrases, and the gate names the others), one bracketed aside
# ("Re of-1a2b3c4d (`a.py:3`, stale cache): fixed in ...", which may hold code
# spans and one level of brackets: "(`finish()` keeps the old state)"; a label,
# so a separator has to follow it: "of-1a2b3c4d (not yet) fixed in ..." is a
# sentence, not an answer), one separator (an em
# or en dash, a spaced hyphen or double hyphen, a colon or a comma), and markup.
_ANSWER_START_RE = re.compile(
    r"[`*_\]]*(?:\s*(?:(?:,|&|\band\b)\s*)?[`\[]*of-[0-9a-f]{8}[`\]]*)*"
    r"\s*(?:\((?:[^()`]|`[^`]*`|\([^()]*\))*\)\s*(?=[\u2014\u2013:,]|--?\s))?"
    r"(?:(?:[\u2014\u2013:,]|--?(?=\s))\s*)?[*_`]*",
)


# Words in a fix's own clause that make it a plan or a question: "fixed by #50
# once it merges", "fixed by #50, will land with the release", "fixed in
# 1a2b3c4 locally", "fixed by #50 after it merges", "fixed by #50 if CI passes",
# "fixed in 1a2b3c4, right?".  A condition counts only when it names the fix
# landing (it, CI, review, merge ...): "fixed by #42 after the refactor" is an
# answer.  Read only up to the end of that clause (:data:`_CLAUSE_END_RE`), so an
# explanation after it ("fixed in 1a2b3c4: the cache is now built once") doesn't
# count against the answer.  Plain English can't be read in full: this catches
# the common forms, and a note that isn't an answer yet is safest written
# without the fix words at all.
_ON_LANDING = (
    r"\b(?:after|when|if|once|as\s+soon\s+as)\s+(?:it|this|that|they|the\s+(?:pr|fix|change|branch)|#\d+"
    r"|ci|tests?|reviews?|merg\w*|approv\w*|deploy\w*|releas\w*|land\w*)\b"
)
_NOT_YET_RE = re.compile(
    r"\?|\b(?:once|pending|yet|later|until|soon|eventually|tbd|wip|will|awaiting|waiting|locally)\b|"
    + _ON_LANDING,
    re.IGNORECASE,
)

# Plan words read anywhere in the clause after the fix's own clause ("fixed by #50 — merging soon", "fixed by #50 — lands after review"): a condition on the fix landing, and words an explanation of a landed
# fix rarely holds.  ("once" or "will" alone may describe the fix: "the cache
# is now built once", so only the start of that clause is read for them.)
_PLAN_LATER_RE = re.compile(
    r"\b(?:soon|eventually|awaiting|waiting)\b|"
    + _ON_LANDING,
    re.IGNORECASE,
)

# Words anywhere after a fix that take it back, say it falls short or say it
# hasn't landed, read to the end of the line whatever the punctuation: "fixed in
# 1a2b3c4 — reverted in 9f8e7d6", "fixed by #50 - not merged", "fixed in 1a2b3c4:
# still broken", "fixed in 1a2b3c4 did not cover this path", "fixed by #50, but
# it couldn't be merged", "fixed by #50. Pending review", "fixed by #50, to be
# merged", "fixed by #42 in the next release", "fixed by #42 — needs review",
# "fixed in 1a2b3c4 (todo: push)".  Any negation counts
# (*not*, a word ending in *n't*, *never*, *cannot*): listing negated verbs one
# by one always leaves one out.  Only "not just" and "not only" don't, as they
# add to the fix.  (The other plan words above are read in the
# fix's own clause only: an explanation often holds "once" or "later" without
# putting the fix off.)  An explanation that happens to hold one of these reads
# as no answer, and the gate's note says which kind of word to change: the safe
# side for a gate.
_TAKEN_BACK_RE = re.compile(
    r"\b\w+n['\u2019]t\b|\b(?:not(?!\s+(?:just|only)\b)|never|cannot|revert(?:s|ed|ing)?|undone|unmerged|unpushed"
    r"|(?:did|does|do|is|was|are|were|wo|ca|could|would|should|had|has|have)nt"
    r"|still\s+(?:broken|open|failing|fails)|incomplete|partial(?:ly)?|pending|wip|tbd"
    r"|(?:yet\s+)?to\s+be\s+(?:merged|landed|released|deployed|pushed|reviewed|approved)"
    r"|todo|to-do|planned|draft|untested|hopefully|maybe|tomorrow"
    r"|rolled\s+back|roll(?:ed|ing)?\s+it\s+back|rollback|backed\s+out"
    r"|next\s+(?:release|version|week|sprint|deploy\w*|pr|commit|push)"
    r"|needs?\s+(?:a\s+|to\s+be\s+)?(?:review\w*|test\w*|merg\w*|approv\w*|deploy\w*|releas\w*|push\w*|land\w*))\b",
    re.IGNORECASE,
)

# Words in a fix's own clause that make the commit or PR the cause, not the
# cure: "fixed in 1a2b3c4 broke this path", "fixed in 1a2b3c4 caused this".  Read
# in that clause only, as an explanation after it often names a cause ("fixed in
# 1a2b3c4: a stale cache caused this").
_REGRESSED_RE = re.compile(
    r"\b(?:broke|breaks|caused|causes|introduced|introduces|regress\w*)\b",
    re.IGNORECASE,
)

# A plan (or a blame) that starts the clause after the fix's own clause: "fixed
# by #50 — once it merges", "fixed in 1a2b3c4 - will land with the release",
# "fixed by #50 — (once it merges)", "fixed in 1a2b3c4 — broke this path",
# "fixed: not yet", "fixed in 1a2b3c4 - reverted in 9f8e7d6".  Only
# its first words are read, past markup, brackets and quotes, as an explanation
# may hold "once" later on.  (A question mark anywhere in it counts too, checked
# apart: a catch-all branch here would rescan the clause for every character of
# leading padding it gives back.)
_PLAN_START_RE = re.compile(
    r"[\s*_`(\[\"'\u201c\u2018]*(?:(?:once|yet|later|until|soon|eventually|will|awaiting|waiting"
    r"|broke|caused|introduced|regressed|not(?!\s+(?:just|only)\b)|reverted|rolled\s+back|backed\s+out"
    r"|todo|to-do|pending|wip|tbd|tomorrow|untested|unmerged|unpushed|hopefully|maybe|partial(?:ly)?|incomplete"
    r"|(?:(?:but|and|it|this|that|is|it['\u2019]s)\s+){0,3}still\s+(?:broken|open|failing|fails|failed|happens|happening"
    r"|reproduces|reproducible|crashes|crashing|there|present|wrong|an?\s+(?:bug|issue|problem))"
    r"|(?:(?:but|and|it|this|that)\s+){0,2}(?:does(?:n['\u2019]?t|\s+not)|did(?:n['\u2019]?t|\s+not))\s+(?:work|help|fix))\b"
    r"|(?:after|when|if|as\s+soon\s+as)\s+(?:it|this|that|they|the\s+(?:pr|fix|change|branch)|#\d+"
    r"|ci|tests?|reviews?|merg\w*|approv\w*|deploy\w*|releas\w*|land\w*)\b)",
    re.IGNORECASE,
)

# Where a fix's clause ends: a colon, a semicolon, a spaced dash or a full stop.
_CLAUSE_END_RE = re.compile(r"[:;]|\s[\u2014\u2013-]\s|\.(?:\s|$)")

# The rest of a code span or link that holds the fix's reference
# ("`8c7464d`", "[8c7464d](https://.../commit/8c7464d?diff=split)"): not prose.
# A parenthesis counts only after a link's "]": "fixed in 1a2b3c4(reverted)" is
# a note on the fix, read like any other.
_REFERENCE_TAIL_RE = re.compile(r"[`*_]*(?:\](?:\([^)\s]*\))?)?[`*_]*")


def _answer_after_handle(line: str) -> str | None:
    """The text where the answer to *line*'s first handle starts; None when the
    line doesn't open with a handle.  Plain words on a quoted line or on a
    pasted finding line are the finding being discussed, not an answer."""
    text = line.strip()
    if text.startswith(">") or _OVERFLOW_LINE_RE.match(text):
        return None
    handle = _OVERFLOW_ACK_LINE_RE.search(text)
    if handle is None or not _ANSWER_PREFIX_RE.fullmatch(text[:handle.start()]):
        return None
    rest = text[handle.end():]
    start = _ANSWER_START_RE.match(rest)
    return rest[start.end():] if start else rest


def _past_reference(after: str) -> str:
    """Return *after* without the rest of the reference it starts in."""
    tail = _REFERENCE_TAIL_RE.match(after)
    return after[tail.end():] if tail else after


def _plain_fix_after(line: str) -> str | None:
    """The text after a fix in plain words (:data:`_PLAIN_VERDICT_RE`) that
    starts the answer to *line*'s first handle, past the fix's reference; None
    when the line holds no such fix."""
    answer = _answer_after_handle(line)
    verdict = _PLAIN_VERDICT_RE.match(answer) if answer is not None else None
    if answer is None or verdict is None:
        return None
    return _past_reference(answer[verdict.end():])


def _fix_has_landed(after: str) -> bool:
    """Whether the words *after* a plain fix leave it standing: not asked as a
    question, put off or named as a cause in its own clause (:data:`_NOT_YET_RE`,
    :data:`_REGRESSED_RE`) or the clause after it (:data:`_PLAN_START_RE`,
    :data:`_PLAN_LATER_RE`), nor taken back later in the line
    (:data:`_TAKEN_BACK_RE`)."""
    # "fixed by #50 once it merges" plans, "fixed in 1a2b3c4, right?" asks,
    # "fixed in 1a2b3c4 broke this" blames.
    clause, *others = _CLAUSE_END_RE.split(after, maxsplit=1)
    if _NOT_YET_RE.search(clause) or _REGRESSED_RE.search(clause) or _TAKEN_BACK_RE.search(after):
        return False
    if others:
        # The next clause says how the fix stands, whether or not words come
        # before the separator: "fixed by #50 — once it merges", "fixed by #50
        # in the parser — once it merges".
        following = _CLAUSE_END_RE.split(others[0], maxsplit=1)[0]
        return (
            "?" not in following
            and _PLAN_START_RE.match(following) is None
            and _PLAN_LATER_RE.search(following) is None
        )
    return True


# A remediation tool's phrase (:data:`_ALL_COMMENT_TERMINAL_MARKERS`).  "Tracked
# in #" needs its number, and "not Tracked in #12" says the opposite.
_TOOL_PHRASE_RE = re.compile(
    r"(?<![Nn]ot )(?:"
    + "|".join(re.escape(m) + (r"\d" if m.endswith("#") else "") for m in _ALL_COMMENT_TERMINAL_MARKERS)
    + ")",
)

# An unticked checkbox: a to-do, not an answer.
_UNTICKED_RE = re.compile(r"\s*(?:[-*+\u2022]|\d+[.)])\s+\[\s?\]")


def _asks(text: str) -> bool:
    """Whether the first sentence of *text* holds a question mark outside code
    and URLs."""
    sentence = re.split(r"\.(?:\s|$)", text, maxsplit=1)[0]
    return "?" in re.sub(r"`[^`]*`|https?://\S*[^\s?]", "", sentence)


def _has_verdict(line: str) -> bool:
    """Whether *line* answers a finding: a remediation tool's verdict phrase
    anywhere on it, or plain words that start the answer to the line's first
    handle.  Those are a fix (:func:`_plain_fix_after`) that has landed
    (:func:`_fix_has_landed`), or a dispute or an issue in the same words as on
    a thread (:func:`_disputes`, :func:`_tracks`)."""
    phrase = _TOOL_PHRASE_RE.search(line)
    if phrase is not None and not _UNTICKED_RE.match(line) and not _asks(line[phrase.start():]):
        return True
    after = _plain_fix_after(line)
    if after is not None:
        return _fix_has_landed(after)
    answer = _answer_after_handle(line)
    return answer is not None and (_disputes(answer) or _tracks(answer))


# ----------------------------------------------------------------------
# Answers on a review thread
# ----------------------------------------------------------------------

# How a reply on a thread states an answer.  A small fixed grammar, listed in
# docs/REFERENCE.md, not a reading of the prose: an answer starts a line, after
# an optional heading or list marker, ticked checkbox, check mark and emphasis,
# so "not fixed", "I'll get this fixed in the next push" and "is this tracked in
# #12?" hold none.
# Anyone can post a long reply, so each run of markup is possessive ("*+"): two
# parts that could share a run would be tried at every split of it.
_REPLY_START = (
    r"(?:#{1,6}\s+)?(?:(?:[-*+\u2022]|\d{1,9}[.)])\s+)?(?:\[[xX]\]\s+)?[*_]*+"
    r"(?:(?:[\u2705\u2714\u2611]\ufe0f?|:(?:white|heavy)_check_mark:)\s*)?[*_]*+"
)
_REPLY_START_RE = re.compile(_REPLY_START)
_LIST_ITEM_RE = re.compile(r"(?:[-*+\u2022]|\d{1,9}[.)])\s")

# "fixed in 1a2b3c4", "Fixed locally in `1a2b3c4`", "Confirmed, and fixed by
# #42", "fixed in the latest push"; or a *bare* "fixed", by itself or before
# punctuation.
# A commit holds at least one digit, so that no English word is one.
_REPLY_FIXED_RE = re.compile(
    _REPLY_START
    + r"(?:(?:confirmed|valid|verified|agreed|right)(?:\s*[,.:;]\s*|\s+)(?:and\s+)?)?"
    r"(?:(?:fixed|addressed|applied|resolved)(?:\s+(?:automatically|locally))?[*_]*\s+[*_]*(?:in|by|with)\s+"
    r"(?:(?:(?:commit|pr|pull\s+request)\s+)?[`\[*_]*"
    r"(?:(?=[0-9a-f]*[0-9])[0-9a-f]{7,40}\b|#[0-9]+\b|https?://\S*[^\s?])"
    r"|the\s+latest\s+(?:push|commit)\b)"
    r"|(?P<bare>fixed)[*_]*(?=\s*(?:[.,:;!\u2014\u2013]|--?\s|$)))",
    re.IGNORECASE,
)

# "disputed: the caller holds the lock", "Not a bug - callers pass a list".
# What follows is the reason.
_DISPUTED_RE = re.compile(
    _REPLY_START
    + r"(?:disputed|not\s+a\s+(?:bug|defect)|false\s+positive)[*_]*\s*(?::|\u2014|\u2013|--?(?=\s))[*_]*\s*",
    re.IGNORECASE,
)
# Where a later sentence of a line starts.  With its capital letter, so that
# "e.g. fixed in 1a2b3c4" starts none.
_SENTENCE_START_RE = re.compile(r"[.!]\s+(?=[*_]*[A-Z])")

# A placeholder or HTML tag, such as the help text's "<reason>"; not a link.
_TAG_RE = re.compile(r"<(?!https?:)[^<>]*>")

# Shortest reason that needs no second word ("intentional"), counted in letters.
_LONG_REASON = 8
# Scripts written without spaces between words (Thai, Lao, Burmese, Khmer,
# Japanese, Chinese), where two letters say about as much as a short word.
_UNSPACED_RE = re.compile(
    r"[\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff]",
)

# "tracked in #12", "Tracked: owner/repo#12", "tracked in issue PROJ-12", a URL,
# "(tracked as [the cache issue](<URL>))".  Only where a line opens: further on, the
# sentence may be about something else ("the other callers are tracked in #12") or
# deny it ("not tracked in #12").
_TRACKED_RE = re.compile(
    _REPLY_START
    + r"[*_(]*+tracked[*_]*+(?:\s+(?:in|by|as|at))?[*_]*+(?:\s*:)?[*_]*+\s+(?:(?:github\s+)?issue\s+)?[*_]*+"
    r"(?:\[(?P<label>(?:[^\[\]]|\[[^\[\]]{0,100}\]){0,300})\]\(<?https?://(?:[^\s>)?]|\?(?=[^\s>)?]))++"
    r"|[`\[<*_]*+(?:https?://(?:[^\s>)\]`?]|\?(?=[^\s>)\]`?]))++"
    r"|(?:(?:[\w.-]+/[\w.-]+)?#\d++|(?-i:[A-Z][A-Z0-9]+-\d++))(?![^\W_])))",
    re.IGNORECASE,
)
# What follows makes it a question: "Tracked in #12, right?"; not a new sentence,
# clause or aside that asks something else ("Tracked in #12 - OK to resolve?").
_TRACKED_ASKS_RE = re.compile(r"\S{0,200}(?<![.!])(?:\s[^.!?(\u2014\u2013-]{0,200})?\?(?![^\W_])")
# An issue named in a link's text, next to which a question mark is the writer's
# ("[#12, right?](<URL>)") and not part of the issue's title.
_NAMED_ISSUE_RE = re.compile(r"#\d|\b[A-Z][A-Z0-9]+-\d")
# A heading or a rule: the line below starts a paragraph.
_BLOCK_LINE_RE = re.compile(r"#{1,6}\s|([-*_])(?:\s*\1){2,}+\s*$")

# Takes an earlier answer back: "Reopened", "Reopened this: still broken",
# "reopened because ..."; not "Reopened the connection after the timeout".
_REOPENED_RE = re.compile(
    _REPLY_START
    + r"reopened(?:\s+(?:this|it|the\s+(?:thread|finding)))?[*_]*+"
    r"(?=\s*(?:[.,:;!\u2014\u2013]|--?\s|$)|\s+(?:because|since|as)\b)",
    re.IGNORECASE,
)

# A line that starts like an answer without being one, so that the gate can say
# what is missing.
_ALMOST_FIXED_RE = re.compile(
    _REPLY_START
    + r"(?:(?:confirmed|valid|verified|agreed|right)(?:\s*[,.:;]\s*|\s+)(?:and\s+)?)?"
    r"(?:fixed|addressed|applied|resolved)\b",
    re.IGNORECASE,
)
_ALMOST_DISPUTED_RE = re.compile(
    _REPLY_START + r"(?:disputed|not\s+a\s+(?:bug|defect)|false\s+positive)\b", re.IGNORECASE,
)
_ALMOST_TRACKED_RE = re.compile(_REPLY_START + r"tracked\b", re.IGNORECASE)
_ALMOST_ANSWER_RE = re.compile(
    "|".join(p.pattern for p in (_ALMOST_FIXED_RE, _ALMOST_DISPUTED_RE, _ALMOST_TRACKED_RE)), re.IGNORECASE,
)

# A line that opens a code fence, at any depth or right after a list marker.
# Backticks later on the line make it inline code.
_FENCE_RE = re.compile(r"\s*((?:[-*+]|\d{1,9}[.)])\s+)?(?:(`{3,})[^`]*|(~{3,}).*)$")

# What a reply says, as :func:`_read_reply` returns it.
REPLY_ANSWERS = "answers"
REPLY_REOPENS = "reopens"
REPLY_UNFINISHED = "unfinished"  # a fix that a later word makes read as a plan or a question
REPLY_NO_COMMIT = "no-commit"  # starts like a fix, but names nothing that fixed it
REPLY_NO_REASON = "no-reason"  # disputed without a reason, or as a question
REPLY_NO_ISSUE = "no-issue"  # tracked, but no issue named
REPLY_NO_ANSWER = "no-answer"


def _drop_comments(line: str, inside: bool, closes_later: bool) -> tuple[str, bool]:
    """Return *line* without its HTML comments, which GitHub doesn't show, and
    whether one is still open at its end.

    *inside* says that the line starts in one.  A comment that is never closed
    (*closes_later* is for the lines below) hides the rest of the text if it
    starts its line, and is plain text otherwise, as GitHub has it.
    """
    text = ""
    while line:
        if inside:
            _, close, line = line.partition("-->")
            inside = not close
            continue
        before, start, after = line.partition("<!--")
        if start and not closes_later and "-->" not in after and (text + before).strip():
            return text + line, False
        text += before
        line = after
        inside = bool(start)
    return text, inside


def _prose(body: str) -> list[tuple[str, str]]:
    """Return *body*'s non-blank lines, stripped, without quotes, HTML comments
    and code blocks, fenced or indented.

    Each comes after the line above it in the same paragraph, or ``""``.
    """
    raw = body.splitlines()
    last_close = max((i for i, line in enumerate(raw) if "-->" in line), default=-1)
    lines: list[tuple[str, str]] = []
    previous = fence = ""
    in_comment = False
    after_blank = True  # an indented line is code after a blank one, else part of the paragraph
    in_list = False  # indented text belongs to the item
    fence_indent = 0  # of a fence right after a list marker: text left of it ends the item
    for i, line in enumerate(raw):
        if fence and line.strip() and len(line) - len(line.lstrip()) < fence_indent:
            fence = ""
        if not fence:
            line, in_comment = _drop_comments(line, in_comment, i < last_close)
        match = _FENCE_RE.match(line)
        marker = (match.group(2) or match.group(3)) if match else ""
        text = line.strip()
        if fence:
            if text.startswith(fence) and not text.strip(fence[0]):
                fence = ""
                after_blank = True
        elif marker:
            fence, previous = marker, ""
            fence_indent = match.start(2 if match.group(2) else 3) if match and match.group(1) else 0
            in_list = in_list or _LIST_ITEM_RE.match(text) is not None
            after_blank = False
        elif not text:
            previous = ""
            after_blank = True
        else:
            indented = line.expandtabs(4).startswith("    ")
            if indented and after_blank and not in_list:
                continue
            if not indented:
                in_list = _LIST_ITEM_RE.match(text) is not None or (in_list and not after_blank)
            after_blank = False
            if not text.startswith(">"):
                lines.append((previous, text))
            previous = "" if _BLOCK_LINE_RE.match(text) else text
    return lines


def _prose_lines(body: str) -> list[str]:
    """:func:`_prose` without the lines above."""
    return [line for _, line in _prose(body)]


def _tool_phrase(line: str) -> str | None:
    """The remediation tool's phrase that *line* starts with, other than in a
    question or, if it says "fixed", when the line takes that back."""
    start = _REPLY_START_RE.match(line)
    phrase = _TOOL_PHRASE_RE.match(line, start.end() if start else 0)
    if phrase is None or _asks(line[phrase.start():]):
        return None
    if phrase.group().startswith("Fixed"):
        fixes = _fixes(line)
        # A phrase that ends a sentence ends its clause too.
        end = phrase.end() - phrase.group().endswith(".")
        if not (_fix_stands(line[end:]) if fixes is None else fixes):
            return None
    return phrase.group()


def _fix_stands(after: str) -> bool:
    """Whether what comes *after* a fix neither plans it, asks about it nor takes
    it back (:func:`_fixes`)."""
    clause, *others = _CLAUSE_END_RE.split(after, maxsplit=1)
    return not (
        _NOT_YET_RE.search(clause) or _REGRESSED_RE.search(clause) or _TAKEN_BACK_RE.search(clause)
        or _asks(after) or (others and _PLAN_START_RE.match(others[0]))
    )


def _fixes(text: str, pos: int = 0) -> bool | None:
    """Whether the fix that starts at *pos* in *text* stands: neither planned,
    asked about nor taken back.  ``None`` if there is none.

    Read for that are the clause that holds the fix, up to its first
    :data:`_CLAUSE_END_RE`, and the first words after it
    (:data:`_PLAN_START_RE`).  Unlike :func:`_fix_has_landed`, which reads a
    roll-up line to its end: on a thread most fixes are followed by an
    explanation, which often holds a "not" or a "never".

    After the start of a line only a fix that names what fixed it counts.
    """
    match = _REPLY_FIXED_RE.match(text, pos)
    if match is None or (pos and match.group("bare")):
        return None
    return _fix_stands(_past_reference(text[match.end():]))


def _line_fixes(line: str) -> bool | None:
    """:func:`_fixes` for *line*, or for a later sentence of it ("Good catch!
    Fixed in 1a2b3c4.") outside inline code."""
    stands = _fixes(line)
    end = ticks = 0
    for sentence in _SENTENCE_START_RE.finditer(line):
        if stands is not None:
            break
        ticks += line.count("`", end, sentence.end())
        end = sentence.end()
        if ticks % 2 == 0:
            stands = _fixes(line, end)
    return stands


def _disputes(text: str, following: str = "") -> bool:
    """Whether *text* starts with a dispute and its reason, other than in a
    question.  A reason is two words or a long one.

    It may stand on the *following* line if *text* ends at the separator, unless
    that line is an answer itself or the next item of the same list.
    """
    match = _DISPUTED_RE.match(text)
    if match is None:
        return False
    reason = text[match.end():]
    if not reason.strip("*_ ") and not (
        _ALMOST_ANSWER_RE.match(following)
        or (_LIST_ITEM_RE.match(text) and _LIST_ITEM_RE.match(following))
    ):
        reason = following
    if _asks(reason):
        return False
    words = re.findall(r"\w+", _TAG_RE.sub(" ", reason))
    letters = "".join(words)
    return len(words) > 1 or len(letters) + len(_UNSPACED_RE.findall(letters)) >= _LONG_REASON


def _tracked(text: str) -> re.Match[str] | None:
    """Match :data:`_TRACKED_RE`, unless the link it names asks something."""
    match = _TRACKED_RE.match(text)
    label = (match["label"] or "") if match else ""
    return None if "?" in label and _NAMED_ISSUE_RE.search(label) else match


def _tracks(text: str) -> bool:
    """Whether *text* starts by naming the issue that tracks the finding, other
    than in a question."""
    match = _tracked(text)
    return match is not None and not _asks(text[match.end():])


def _names_issue(body: str) -> bool:
    """Whether *body* says that an issue tracks the finding it is about.

    Any other mention of an issue or PR ("Fixed by #42", "the same shape as
    #12") is only that.  The line (:data:`_TRACKED_RE`) has to start a paragraph
    or list item or follow a finished one, so that a sentence wrapped before
    "tracked" isn't cut in two.
    """
    return any(
        (match := _tracked(line)) is not None
        and not _TRACKED_ASKS_RE.match(line, match.end())
        and (not previous or previous.endswith((".", "!")) or _LIST_ITEM_RE.match(line) is not None)
        for previous, line in _prose(body)
    )


def _read_reply(body: str) -> str:
    """Return what a thread reply says, as one of the ``REPLY_*`` values.

    Any line may hold the answer.  "Reopened" wins over an answer in the same
    reply, and the first near miss is the one reported.
    """
    lines = _prose_lines(body)
    if any(_REOPENED_RE.match(line) for line in lines):
        return REPLY_REOPENS
    near_miss = REPLY_NO_ANSWER
    for line, following in zip(lines, [*lines[1:], ""], strict=False):
        fixes = _line_fixes(line)
        if fixes or _tool_phrase(line) or _disputes(line, following) or _tracks(line):
            return REPLY_ANSWERS
        if near_miss == REPLY_NO_ANSWER:
            if fixes is not None:
                near_miss = REPLY_UNFINISHED
            elif _ALMOST_FIXED_RE.match(line):
                near_miss = REPLY_NO_COMMIT
            elif _ALMOST_DISPUTED_RE.match(line):
                near_miss = REPLY_NO_REASON
            elif _ALMOST_TRACKED_RE.match(line):
                near_miss = REPLY_NO_ISSUE
    return near_miss


def _states_dispute(body: str) -> bool:
    """Whether *body*, which holds an answer, only disputes the finding: no line
    says that it is fixed or tracked too."""
    lines = _prose_lines(body)
    disputes = [
        _disputes(line, following) or (_tool_phrase(line) or "").startswith("Could not prove")
        for line, following in zip(lines, [*lines[1:], ""], strict=False)
    ]
    return any(disputes) and not any(
        _line_fixes(line) or _tracks(line) or (_tool_phrase(line) and not disputed)
        for line, disputed in zip(lines, disputes, strict=True)
    )


def _states_change(body: str) -> bool:
    """Whether a line of *body* says that the finding is fixed or tracked."""
    return any(
        _line_fixes(line) or _tracks(line) or (_tool_phrase(line) or "").startswith(("Fixed", "Tracked"))
        for line in _prose_lines(body)
    )


# Printed under the overflow list.  These findings have no thread to reply on,
# and nothing else on the PR says that an answer has a set form.  Outside the
# sentinel pair, so it is not part of the block consumers parse.  It must never
# contain the roll-up marker itself: a PR comment that quotes the review would
# then be read as a roll-up, and a quoted finding whose own text holds a verdict
# phrase ("... says it is Tracked in #12 ...") would count as answered.
_OVERFLOW_ANSWER_HINT = (
    "*These findings have no thread to reply on. To answer one, someone with "
    "write access adds a PR comment that lists its `of-…` handle with `fixed in <commit>`, "
    "`disputed: <reason>` or `tracked in #<issue>`, in the form "
    "[the reference describes](https://github.com/thomas-sodon/answerable-ai-review"
    "/blob/main/docs/REFERENCE.md#what-counts-as-answered). A failing reply-coverage check "
    "prints the same instructions.*"
)

# In the footer of every review: how to answer the findings that do have a
# thread.  The forms are the ones :func:`_read_reply` reads.
_INLINE_ANSWER_HINT = (
    "To answer an inline finding, someone with write access resolves its thread or "
    "replies on it with a line that starts with `fixed in <commit>`, "
    "`disputed: <reason>` or `tracked in #<issue>`."
)

# Why an acknowledgement someone wrote for an overflow finding was not counted
# (:attr:`UnrepliedComments.overflow_notes`).  The roll-up is a strict format
# with no thread to show a mistake on, so the reply-coverage gate reports these
# instead of leaving a well-meant answer silently ignored.
ACK_WITHOUT_VERDICT = "without-verdict"  # listed on a roll-up line with no verdict phrase
ACK_NOT_FIRST = "not-first"  # after another handle on a verdict line; only the first counts
ACK_IN_REVIEW = "in-review"  # written in a review body; only PR comments are read
ACK_WITHOUT_MARKER = "without-marker"  # a verdict line in a comment with no roll-up marker
ACK_PASTED_FINDING = "pasted-finding"  # on a line that reads as the finding itself, copied from the review
ACK_FIX_HELD_BACK = "fix-held-back"  # a plain fix that a later word makes read as unfinished
ACK_NO_WRITE = "no-write"  # a valid acknowledgement by someone who can't answer


def _overflow_fingerprint(finding: ReviewFinding) -> str:
    """Return a compact, stable ``of-<hash8>`` handle for an overflow *finding*.

    Derived from ``severity|file|line`` when *line* is a real diff line — every
    one of which the reviewer re-derives deterministically from the diff.  The
    title is deliberately *not* part of that identity: it is LLM-authored prose
    that gets re-worded on nearly every run, so folding it in minted a fresh
    handle for the same logical finding each review and no acknowledgement could
    ever stick.  The legacy title-derived key stays computable via
    :func:`_legacy_overflow_fingerprint` so acks already posted against it keep
    matching.

    When ``line <= 0`` the site alone is *not* an identity: a file-level finding
    carries no line, so every finding of one severity in that file would collapse
    to a single handle — acking one would suppress the rest and the union merge
    would drop them outright.  There the sorted normalized title is folded back
    in (making the handle identical to the legacy key), trading ack stability for
    distinctness, which is the safe direction.

    Raises ``ValueError`` when *severity* or *file* is empty: without them the
    identity is not re-derivable, so the handle would be unackable — fail loudly
    at mint time rather than emit one.  Callers must drop such a finding before
    rendering it (see :meth:`PRReviewer._parse_review_response`).
    """
    if not finding.severity or not finding.file:
        raise ValueError(
            "overflow fingerprint needs a non-empty severity and file; "
            f"got severity={finding.severity!r} file={finding.file!r}",
        )
    if finding.line <= 0:
        return _legacy_overflow_fingerprint(finding)
    raw = f"{finding.severity}|{finding.file}|{finding.line}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
    return f"of-{digest}"


def _legacy_overflow_fingerprint(finding: ReviewFinding) -> str:
    """Return the legacy ``severity|file|line|sorted-normalized-title`` handle.

    Retained only so an acknowledgement posted before the identity moved still
    matches the finding it answered; nothing emits this handle any more.
    """
    tokens = " ".join(sorted(_normalize_title(finding.title)))
    raw = f"{finding.severity}|{finding.file}|{finding.line}|{tokens}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
    return f"of-{digest}"


def _acking_handles(finding: OverflowFinding) -> set[str]:
    """Return every handle that may legitimately acknowledge *finding*.

    The finding's own embedded handle, the canonical coarse
    ``severity|file|line`` handle, and the legacy title-derived one, all
    recomputed from the parsed block line's own fields — so an ack posted under
    any of those keys still answers the finding.

    The canonical handle is required in its own right: a finding parsed out of a
    block rendered before the move from title-derived to site-derived identity
    carries the *title*-derived handle as its ``fingerprint``, so without it the
    set would be the legacy key twice and an ack recorded under the coarse
    handle would fail to answer a legacy-rendered survivor of
    :meth:`PRReviewer._union_overflow_findings`.

    Same-site collapse is deliberate and *asymmetric with the union*: for
    ``line > 0`` two genuinely-different findings at one ``severity|file|line``
    share a handle, so :meth:`PRReviewer._union_overflow_findings` keeps both as
    separate entries while an ack for either handle answers both.  That is
    intentional — the handle must stay derivable from facts the reviewer
    re-derives identically on every run, and folding the title back in only when
    a sibling finding happens to share the site would make one finding's handle
    depend on whether the *other* was emitted that review, flipping it between
    the coarse and title-derived keys and resurrecting the re-minted-handle
    treadmill the coarse handle exists to end.  So distinct same-site findings
    cannot be acknowledged independently; the union still preserves both
    because dropping one loses it even from an *unacked* audit, which is the
    strictly worse failure.
    """
    probe = ReviewFinding(
        file=finding.file, line=finding.line, severity=finding.severity,
        title=finding.title, description="", fix_plan="",
    )
    return {
        finding.fingerprint,
        _overflow_merge_key(finding),
        _legacy_overflow_fingerprint(probe),
    }


def _overflow_merge_key(finding: OverflowFinding) -> str:
    """Return the canonical cross-block dedupe key for a *parsed* finding.

    The union merge must not key on the raw embedded ``of-<hash>`` handle: a
    block rendered before the move from title-derived to site-derived identity
    embedded the *title*-derived handle, which the reviewer re-minted on every
    reworded review, so one still-open finding carries a different handle in
    each historical block.  Keying on those raw handles would survive the union
    once per legacy review instead of collapsing to a single entry —
    over-reporting exactly the PRs reviewed across the identity move.
    Recomputing the coarse ``severity|file|line`` handle
    canonicalizes every such rendering onto one key.

    A file-level finding (``line <= 0``) has no coarse identity — there the
    handle *is* the title-derived key — so its own fingerprint is the key,
    keeping two distinct file-level findings apart.
    """
    if finding.line <= 0:
        return finding.fingerprint
    return _overflow_fingerprint(ReviewFinding(
        file=finding.file, line=finding.line, severity=finding.severity,
        title=finding.title, description="", fix_plan="",
    ))


# ----------------------------------------------------------------------
# Overflow-findings parsing (read side)
# ----------------------------------------------------------------------

# Parses one rendered overflow line:
#   ``- [of-<hash> ]**<file>:<line>** [<severity>] — <title>[: <description>]``
# The ``of-<hash>`` handle is present in the hardened block and absent in the
# legacy block (recomputed via :func:`_overflow_fingerprint` when missing).
# This reader keeps every severity; a downstream consumer may keep only ``bug``.
_OVERFLOW_LINE_RE = re.compile(
    r"^-\s+"
    r"(?:(of-[0-9a-f]{8})\s+)?"
    r"\*\*(.+?):(-?\d+)\*\*\s+"
    r"\[([a-z]+)\]\s*"
    r"—\s*"
    r"(.+?)"
    # Title/description boundary is the reviewer's ``": "`` (colon + space); a
    # bare ``A:B`` colon stays in the title.  A lone trailing colon (the
    # stripped ``"Title: "`` empty-description form) closes the title.
    r"(?::\s+(.*)|:)?$",
)

# Matches an ``of-<hash>`` handle anywhere in an acknowledgement-comment line.
_OVERFLOW_ACK_LINE_RE = re.compile(r"of-[0-9a-f]{8}")

# Matches an AI reviewer finding root: one of the severity icons emitted by
# :meth:`_format_finding_body` (🐛 bug / 💡 suggestion / ✏️ nit) followed by the
# bold title, across every severity the reviewer posts.  The icons are part of
# the wire contract downstream consumers match verbatim.
_AI_FINDING_RE = re.compile(
    r"^(?:\U0001f41b|\U0001f4a1|✏️)\s+\*\*(.+?)\*\*",
)


@dataclass(frozen=True)
class OverflowFinding:
    """An overflow finding parsed back out of a review body.

    Keeps every severity (not just ``bug``) so the reply-coverage gate can audit
    suggestions and nits too.  ``fingerprint`` is the stable ``of-<hash8>``
    handle — taken from the hardened block, or recomputed from the parsed fields
    for a legacy line.
    """

    fingerprint: str
    file: str
    line: int
    severity: str
    title: str
    description: str


def _extract_overflow_block(body: str) -> str | None:
    """Return the raw overflow-list text from a review *body*, or ``None``.

    Prefers the sentinel-delimited block; falls back to the legacy
    ``**Additional findings**`` header, collecting the bullet lines up to the
    next blank-line section boundary.
    """
    if not body:
        return None
    open_idx = body.find(_OVERFLOW_SENTINEL_OPEN)
    if open_idx != -1:
        close_idx = body.find(_OVERFLOW_SENTINEL_CLOSE, open_idx)
        if close_idx != -1:
            return body[open_idx + len(_OVERFLOW_SENTINEL_OPEN):close_idx]
    header_idx = body.find(_OVERFLOW_LEGACY_HEADER)
    if header_idx == -1:
        return None
    rest = body[header_idx + len(_OVERFLOW_LEGACY_HEADER):]
    chunk = rest.split("\n\n", 1)[0]
    lines = [ln for ln in chunk.splitlines() if ln.strip().startswith("- ")]
    return "\n".join(lines) if lines else None


def _parse_overflow_findings(body: str) -> list[OverflowFinding]:
    """Parse every overflow finding rendered in a review *body*.

    Reads the sentinel-delimited block (legacy-header fallback), parsing each
    bullet across all severities.  Uses the embedded ``of-<hash>`` handle when
    present, otherwise recomputes it via :func:`_overflow_fingerprint`.  A line
    that does not match the rendered shape is skipped without raising.
    """
    block = _extract_overflow_block(body)
    if block is None:
        return []
    findings: list[OverflowFinding] = []
    for line in block.splitlines():
        match = _OVERFLOW_LINE_RE.match(line.strip())
        if match is None:
            continue
        handle, file, line_str, severity, title, description = match.groups()
        title = title.strip()
        line_no = int(line_str)
        fingerprint = handle or _overflow_fingerprint(
            ReviewFinding(
                file=file, line=line_no, severity=severity,
                title=title, description="", fix_plan="",
            ),
        )
        findings.append(OverflowFinding(
            fingerprint=fingerprint,
            file=file,
            line=line_no,
            severity=severity,
            title=title,
            description=(description or "").strip(),
        ))
    return findings


def _ack_lines(body: str) -> list[str]:
    """Return the lines of *body* that may acknowledge a finding, none if it is
    no roll-up.

    The marker has to stand on a line of the comment's own, and so does an
    acknowledgement (:func:`_prose_lines`): someone who quotes a roll-up to turn
    it down doesn't repeat it.
    """
    # The marker is an HTML comment itself, so swap it for a character before
    # those are dropped.  One already in the comment must not pass for it.
    lines = _prose_lines(body.replace("\0", " ").replace(_OVERFLOW_ACK_SENTINEL, "\0"))
    if not any("\0" in line for line in lines):
        return []
    return [line.replace("\0", " ").strip() for line in lines]


def _parse_overflow_ack(comment_bodies: list[str]) -> set[str]:
    """Return the ``of-<hash>`` handles marked terminal on the roll-up comment.

    Scans *comment_bodies* for the one(s) carrying :data:`_OVERFLOW_ACK_SENTINEL`
    and collects an ``of-<hash>`` handle only from a line that *also* carries a
    verdict (:func:`_has_verdict`: one of :data:`_ALL_COMMENT_TERMINAL_MARKERS`,
    or a plain one such as "fixed in 1a2b3c4") — a fingerprint whose overflow
    finding has an answering verdict.  A handle that merely co-occurs with the
    sentinel (an in-progress line, a quoted finding, or prose) is *not* treated
    as answered, so the reply-coverage gate cannot pass an overflow finding that
    was never actually closed.
    """
    acked: set[str] = set()
    for body in comment_bodies:
        for line in _ack_lines(body):
            if not _has_verdict(line):
                continue
            # Collect only the FIRST handle on the line — the one the roll-up keyed
            # the verdict to.  Collecting every handle would also ack a handle
            # merely quoted in the verdict text (e.g.
            # ``of-aaaaaaaa — Fixed automatically (was a dup of of-bbbbbbbb)``),
            # treating a never-closed finding as answered — the unsafe direction.
            acked.update(_OVERFLOW_ACK_LINE_RE.findall(line)[:1])
    return acked


def _drop_acked(findings: list[OverflowFinding], acked: set[str]) -> list[OverflowFinding]:
    """Return the *findings* that no handle in *acked* answers.

    A finding's own site handle always counts.  Its other handles
    (:func:`_acking_handles`) count only if no other finding has them: anyone
    can submit a review, so a block could list an open finding under a handle
    that was acknowledged for something else.  For the same reason what is
    returned carries the site handle, the one that will count.
    """
    owners: dict[str, set[str]] = {}
    for finding in findings:
        key = _overflow_merge_key(finding)
        for handle in (key, finding.fingerprint):
            owners.setdefault(handle, set()).add(key)

    def is_acked(finding: OverflowFinding) -> bool:
        key = _overflow_merge_key(finding)
        return key in acked or any(
            owners.get(handle, {key}) == {key} for handle in _acking_handles(finding) & acked
        )

    return [replace(f, fingerprint=_overflow_merge_key(f)) for f in findings if not is_acked(f)]


def _parse_overflow_ack_listed(bodies: list[str]) -> set[str]:
    """Return every ``of-<hash>`` handle a roll-up body keys a line to.

    The first handle on each line of a body carrying
    :data:`_OVERFLOW_ACK_SENTINEL`, whether or not the line has a verdict
    or is quoted or code.  Used only to explain a failing reply-coverage gate: a handle listed here that
    :func:`_parse_overflow_ack` did not collect was acknowledged in a way the
    gate does not count, and the person who wrote it needs to be told why.
    """
    listed: set[str] = set()
    for body in bodies:
        if _OVERFLOW_ACK_SENTINEL not in body:
            continue
        for line in body.splitlines():
            listed.update(_OVERFLOW_ACK_LINE_RE.findall(line)[:1])
    return listed


def _parse_overflow_ack_pasted(comment_bodies: list[str]) -> set[str]:
    """Return the handles a roll-up body lists on a line copied from the review.

    A line that matches the rendered finding shape is the finding itself, so a
    plain verdict added to its end ("- of-aaaaaaaa **a.py:3** [bug] — Stale
    cache — fixed in 1a2b3c4") cannot be told from the finding's own text and is
    not counted.  Like :func:`_parse_overflow_ack_listed` this exists only so the
    gate can say why: the verdict needs a line of its own.  A handle that also
    starts a line of its own is left out, as its author already did that.
    """
    pasted: set[str] = set()
    elsewhere: set[str] = set()
    for body in comment_bodies:
        for line in _ack_lines(body):
            first = _OVERFLOW_ACK_LINE_RE.findall(line)[:1]
            if _OVERFLOW_LINE_RE.match(line.strip()):
                pasted.update(first)
            else:
                elsewhere.update(first)
    # A finding pasted as context and answered on a line of its own: what is
    # wrong with that answer is the thing to say, not the pasted line.
    return pasted - elsewhere


def _parse_overflow_ack_held_back(comment_bodies: list[str]) -> set[str]:
    """Return the handles a roll-up body answers with a plain fix that a later
    word makes read as unfinished (a ``?``, *once*, *will*, *didn't*,
    *pending*, *reverted* ...), so :func:`_parse_overflow_ack` did not count it.
    Like :func:`_parse_overflow_ack_listed` this exists only so the gate can say
    why: the line has a verdict, and the word that held it back is the thing
    to change, not the verdict.
    """
    held_back: set[str] = set()
    for body in comment_bodies:
        for line in _ack_lines(body):
            after = _plain_fix_after(line)
            if after is not None and not _has_verdict(line):
                held_back.update(_OVERFLOW_ACK_LINE_RE.findall(line)[:1])
    return held_back


def _parse_overflow_ack_trailing(comment_bodies: list[str]) -> set[str]:
    """Return the handles that follow the first one on a roll-up verdict line.

    :func:`_parse_overflow_ack` deliberately counts only the first handle on a
    line, so ``of-aaaaaaaa, of-bbbbbbbb — Fixed automatically`` answers the
    first finding and not the second.  Its author has every reason to think it
    answered both; like :func:`_parse_overflow_ack_listed` this exists only so
    the gate can say why it did not.
    """
    trailing: set[str] = set()
    for body in comment_bodies:
        for line in _ack_lines(body):
            if _has_verdict(line):
                trailing.update(_OVERFLOW_ACK_LINE_RE.findall(line)[1:])
    return trailing


def _parse_overflow_ack_unmarked(comment_bodies: list[str]) -> set[str]:
    """Return the handles a comment *without* the roll-up marker keys a verdict to.

    The first handle on each line that carries a verdict phrase, in a comment
    lacking :data:`_OVERFLOW_ACK_SENTINEL`: ``of-aaaaaaaa — Fixed automatically``
    posted as a plain comment is an acknowledgement in every way but the
    marker, and the gate does not read it.  A handle merely mentioned in
    discussion, with no verdict on its line, is not collected, and neither is a
    quoted line or a pasted overflow finding line: a finding whose own text
    holds a verdict phrase ("... says it is Tracked in #12") is the review being
    discussed, not answered.  Like :func:`_parse_overflow_ack_listed` this
    exists only to explain a failing gate.
    """
    unmarked: set[str] = set()
    for body in comment_bodies:
        if _ack_lines(body):
            continue
        for line in _prose_lines(body):
            if not _OVERFLOW_LINE_RE.match(line) and _has_verdict(line):
                unmarked.update(_OVERFLOW_ACK_LINE_RE.findall(line)[:1])
    return unmarked


def _extract_thread_title(body: str) -> str | None:
    """Return the first markdown bold block in *body*, or ``None``."""
    match = _THREAD_TITLE_RE.search(body)
    if match is None:
        return None
    return match.group(1).strip() or None


def _fuzzy_title_match(a: frozenset[str], b: frozenset[str]) -> bool:
    """Return True if two normalized title token-sets describe the same finding."""
    if len(a) < _FUZZY_MIN_SIGNIFICANT_TOKENS or len(b) < _FUZZY_MIN_SIGNIFICANT_TOKENS:
        return False
    smaller = min(len(a), len(b))
    return len(a & b) / smaller >= _FUZZY_THRESHOLD


class AnswerError(RuntimeError):
    """Claude twice gave an answer that is not the JSON the prompt asks for."""


@dataclass
class ReviewFinding:
    """A single issue found during code review."""

    file: str
    line: int
    severity: str  # "bug", "suggestion", "nit"
    title: str
    description: str
    fix_plan: str
    suggested_code: str | None = None


@dataclass
class RefutedFinding:
    """A finding the adversarial verifier disproved, with its reason."""

    finding: ReviewFinding
    reason: str


@dataclass
class RevisedFinding:
    """A finding the adversarial verifier corrected: *revised* replaced *original*."""

    original: ReviewFinding
    revised: ReviewFinding
    reason: str


@dataclass
class DuplicateFinding:
    """A finding the dedupe session matched to feedback already on the PR."""

    finding: ReviewFinding
    existing: str  # Human-readable label of the existing item it repeats
    reason: str
    # The review thread it repeats, when the existing item is one (``T<n>``)
    thread: ReviewThread | None = None


@dataclass
class PersistingFinding:
    """A bug the dedupe session matched to a *resolved* thread it still affects.

    Not posted as a new comment: :meth:`PRReviewer.post_review` replies on
    *thread* that the defect persists and unresolves it.
    """

    finding: ReviewFinding
    thread: ReviewThread
    existing: str  # Human-readable label of the thread
    reason: str


@dataclass
class FixedThread:
    """An open review thread the fix-check session settled against current code.

    Its defect is fixed or, with *disputed*, the answer disputing it is right.
    In :attr:`ReviewResult.rejected` that answer is wrong instead.  Nothing is
    posted yet: :meth:`PRReviewer.post_review` re-checks it against the threads
    as they are at posting time, resolves it unless rejected, and replies why.
    """

    thread: ReviewThread
    reason: str
    disputed: bool = False


@dataclass
class ReviewResult:
    """Complete review output.

    ``findings`` are the findings that survived adversarial verification (or
    every finding, when verification is off or could not run), with any
    verifier corrections already applied; ``refuted`` holds the ones the
    verifier disproved, which are never posted; ``revised`` records each
    correction, whose ``revised`` finding is the one in ``findings``;
    ``duplicates`` holds findings the dedupe session matched to feedback
    already on the PR, which are never posted either; ``persisting`` holds
    bugs it matched to a resolved thread, which posting reopens instead;
    ``fixed`` holds open threads the fix-check session found fixed or rightly
    disputed, which posting resolves; ``rejected`` those whose dispute the code
    contradicts, which posting replies on; ``unusable`` names the passes after the review whose
    answer was unusable twice, which fail the run once the findings are posted;
    ``unreviewed`` names the files the size limits left out or cut short.
    """

    findings: list[ReviewFinding] = field(default_factory=list)
    summary: str = ""
    tokens_used: int = 0
    cost_usd: float | None = None
    diff: str = ""
    refuted: list[RefutedFinding] = field(default_factory=list)
    revised: list[RevisedFinding] = field(default_factory=list)
    duplicates: list[DuplicateFinding] = field(default_factory=list)
    persisting: list[PersistingFinding] = field(default_factory=list)
    fixed: list[FixedThread] = field(default_factory=list)
    rejected: list[FixedThread] = field(default_factory=list)
    unusable: list[str] = field(default_factory=list)
    unreviewed: Unreviewed = field(default_factory=Unreviewed)


@dataclass
class ReviewThread:
    """A PR review comment thread with resolution state."""

    thread_id: str       # GraphQL node ID for the resolve/unresolve mutations
    comment_id: int      # REST numeric ID for in_reply_to
    path: str            # File path
    body: str            # Root comment body text
    reply_bodies: list[str] = field(default_factory=list)  # Individual reply bodies (excludes root)
    reply_authors: list[str] = field(default_factory=list)  # Login per reply; a bot's ends in "[bot]", "" if unknown
    is_resolved: bool = False
    is_outdated: bool = False  # True when the commented code has changed
    line: int | None = None  # Root comment's line (current, else original)
    author: str = ""         # Root comment author's login ("" when unknown)
    resolved_by: str = ""    # Login of whoever resolved it; a bot's ends in "[bot]"


@dataclass
class PostReviewResult:
    """Outcome of posting a review."""

    posted: list[ReviewFinding]     # New findings posted as inline comments
    reopened: list[ReviewFinding]   # Bugs replied to on resolved threads, which were unresolved
    filtered: list[ReviewFinding]   # Findings skipped (tracked by issues)
    skipped: list[ReviewFinding]    # Findings skipped (existing unresolved threads)
    disputed: list[ReviewFinding] = field(default_factory=list)  # Findings escalated to issues after a disputing reply
    resolved: list[ReviewThread] = field(default_factory=list)  # Fixed or rightly disputed threads resolved with a reply
    rejected: list[ReviewThread] = field(default_factory=list)  # Threads whose dispute got a reply contradicting it
    unresolvable: list[ReviewThread] = field(default_factory=list)  # Fixed threads GitHub refused to resolve


@dataclass
class UnrepliedComments:
    """The reviewer's own findings still lacking an answer.

    Produced by :meth:`PRReviewer.find_unreplied_comments`.  ``inline`` holds
    the threads nobody answered and ``inline_notes`` says why, by thread ID
    (:meth:`PRReviewer._unanswered_reason`).  ``overflow`` holds the overflow
    findings whose ``of-<hash>`` fingerprint is absent from the acknowledgement
    roll-up.  Both lists empty means every posted finding has been answered.
    ``overflow_notes`` explains, for the overflow findings someone did try to
    acknowledge, why the attempt did not count; it never changes which findings
    are reported.
    """

    inline: list[ReviewThread] = field(default_factory=list)
    overflow: list[OverflowFinding] = field(default_factory=list)
    # fingerprint -> why an acknowledgement someone wrote for that unanswered
    # overflow finding was not counted (one of the ``ACK_*`` reasons).  Absent
    # for a finding nobody tried to acknowledge.
    overflow_notes: dict[str, str] = field(default_factory=dict)
    inline_notes: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class _Verdict:
    """One parsed verifier verdict for a finding."""

    verdict: str  # "confirmed", "refuted", or "revised"
    reason: str
    revision: dict[str, Any] | None = None


def _review_query_options(stats: RunStats) -> QueryOptions:
    """Options for every reviewer query.

    Shared by every session.  :func:`query` itself limits them all to
    read-only tools.  No resume/continue option exists on
    :class:`QueryOptions`, so every :func:`query` made with these options
    starts a fresh session.
    """
    return QueryOptions(model=REVIEW_MODEL, effort=REVIEW_EFFORT, stats=stats)


def _finding_problem(item: Any) -> str | None:
    """Return why *item* cannot be used as a finding, or ``None`` if it can.

    Without a file a finding cannot be posted anywhere, so it would be lost.
    """
    if not isinstance(item, dict):
        return "is not an object"
    for name in ("file", "title"):
        if not isinstance(item.get(name), str) or not item[name].strip():
            return f"has no {name}"
    for name in ("description", "fix_plan", "suggested_code"):
        if not isinstance(item.get(name), str | None):
            return f"has a {name} that is not text"
    return None


def _answer_problem(data: Any, key: str) -> str | None:
    """Return why *data* is not an object whose *key* is a list of objects.

    ``None`` means it is.  Findings are held to :func:`_finding_problem` too.
    The reason quotes nothing from the answer.
    """
    if not isinstance(data, dict):
        return "no JSON object found"
    items = data.get(key)
    if not isinstance(items, list):
        return f"no {key} list"
    for number, item in enumerate(items, 1):
        if key == "findings":
            problem = _finding_problem(item)
        else:
            problem = None if isinstance(item, dict) else "is not an object"
        if problem:
            return f"{key} entry {number} {problem}"
    if key == "findings" and not isinstance(data.get("summary"), str | None):
        return "the summary is not text"
    return None


def _author_login(author: Any) -> str:
    """Return the login of a GraphQL *author*, or ``""`` for a deleted account.

    A bot's gets the ``[bot]`` suffix that GraphQL leaves out, since a person
    may have the same login without it.
    """
    if not isinstance(author, dict):
        return ""
    login = str(author.get("login") or "")
    if login and author.get("__typename") == "Bot" and not login.endswith("[bot]"):
        login += "[bot]"
    return login


def _safe_int(value: object, default: int = 0) -> int:
    """Convert *value* to ``int``, returning *default* on failure."""
    try:
        return int(value)  # type: ignore[call-overload, no-any-return]
    except (TypeError, ValueError):
        return default


class PRReviewer:
    """Reviews pull requests and posts inline comments."""

    def __init__(
        self,
        github_repo: str,
        *,
        gh_timeout: int = 30,
        max_diff_chars: int = 80_000,
        max_files: int = 50,
        max_shards: int = 1,
        code_host: CodeHost | None = None,
        verify_findings: bool = True,
        dedupe_findings: bool = True,
        resolve_fixed: bool = True,
        trusted_bots: str = "",
    ) -> None:
        self._repo = github_repo
        self._trusted_bots = {
            login.lower().removesuffix("[bot]")
            for login in trusted_bots.replace(",", " ").split()
        }
        self._permissions: dict[str, str] = {}
        self._unreadable: set[str] = set()
        self.stats = RunStats()
        self._verify_findings = verify_findings
        self._dedupe_findings = dedupe_findings
        self._resolve_fixed = resolve_fixed
        self._max_diff_chars = max_diff_chars
        self._max_files = max_files
        self._max_shards = max_shards
        self._host = code_host or GitHubClient(
            github_repo, timeout=gh_timeout,
        )

    # ------------------------------------------------------------------
    # Data fetching (delegate to CodeHost)
    # ------------------------------------------------------------------

    def get_pr_diff(self, pr_number: int) -> str:
        """Fetch the PR diff."""
        return self._host.get_pr_diff(pr_number)

    def get_pr_info(self, pr_number: int) -> dict[str, str]:
        """Fetch PR title and body."""
        return self._host.get_pr_info(pr_number)

    # ------------------------------------------------------------------
    # Issue-aware filtering
    # ------------------------------------------------------------------

    def _tracking_issues(self) -> list[dict[str, Any]] | None:
        """Return the open issues that may track a finding, ``None`` on failure."""
        return self._host.list_issues(
            state="open", labels=[_ISSUE_LABEL], limit=_ISSUE_LIMIT,
        )

    @staticmethod
    def _find_matching_issue(
        finding: ReviewFinding,
        issues: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        """Return the first open issue that tracks *finding*, or ``None``.

        Such an issue carries :data:`_ISSUE_LABEL`, has the finding's title
        (:func:`_title_key`, less the "AI Review:" that
        :meth:`_create_issue_for_disputed_finding` adds) and names its file.
        The label matters most: anyone can open an issue on a public
        repository, and a matching one hides the finding.
        """
        file_lower = finding.file.lower()
        key = _title_key(finding.title)
        if not file_lower or not key:
            return None
        # "a.py" must not match "data.py", "my-a.py", "a.pylib" or "a.py.bak".
        names_file = re.compile(
            r"(?<![a-z0-9_/\\.-])" + re.escape(file_lower) + r"(?![a-z0-9_/\\-]|\.[a-z0-9])",
        )
        for issue in issues:
            labels = {
                str(label.get("name") if isinstance(label, dict) else label).lower()
                for label in issue.get("labels") or []
            }
            title = (issue.get("title") or "").strip()
            own_title = title
            if title.lower().startswith(_ISSUE_TITLE_PREFIX.lower()):
                own_title = title[len(_ISSUE_TITLE_PREFIX):]
            if (
                _ISSUE_LABEL in labels
                and _title_key(own_title) == key
                and names_file.search(f"{title} {issue.get('body') or ''}".lower())
            ):
                return issue
        return None

    @staticmethod
    def _is_finding_tracked(
        finding: ReviewFinding,
        issues: list[dict[str, Any]],
    ) -> bool:
        """Return ``True`` if an open issue already tracks this finding."""
        return PRReviewer._find_matching_issue(finding, issues) is not None

    def _filter_tracked_findings(
        self,
        findings: list[ReviewFinding],
    ) -> list[ReviewFinding]:
        """Remove findings already tracked by open GitHub issues.

        Applies to every severity — once a finding has an `ai-review` issue
        the comment-remediation workflow stops needing the inline reminder.
        Fails open: if the issues can't be read, every finding is kept.
        """
        issues = self._tracking_issues()
        if not issues:  # None (API error) or empty list
            return findings

        filtered: list[ReviewFinding] = []
        for finding in findings:
            if self._is_finding_tracked(finding, issues):
                logger.info(
                    "Skipping %s '%s' in %s — tracked by open issue",
                    finding.severity,
                    finding.title,
                    finding.file,
                )
            else:
                filtered.append(finding)
        return filtered

    # ------------------------------------------------------------------
    # Thread-aware deduplication
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_review_threads(
        raw_nodes: list[dict[str, Any]],
    ) -> list[ReviewThread]:
        """Convert raw GraphQL thread nodes into :class:`ReviewThread` objects."""
        threads: list[ReviewThread] = []
        for node in raw_nodes:
            comments_obj = node.get("comments") or {}
            comments = comments_obj.get("nodes") or []
            # Filter to dict entries only — GraphQL can return null nodes.
            comments = [c for c in comments if isinstance(c, dict)]
            if not comments:
                continue
            root = comments[0]
            reply_bodies = [c.get("body") or "" for c in comments[1:]]
            reply_authors = [_author_login(c.get("author")) for c in comments[1:]]
            raw_line = root.get("line")
            if raw_line is None:
                raw_line = root.get("originalLine")
            threads.append(ReviewThread(
                thread_id=node.get("id", ""),
                comment_id=_safe_int(root.get("databaseId")),
                path=root.get("path") or "",
                body=root.get("body") or "",
                reply_bodies=reply_bodies,
                reply_authors=reply_authors,
                is_resolved=bool(node.get("isResolved", False)),
                is_outdated=bool(node.get("isOutdated", False)),
                line=_safe_int(raw_line) if raw_line is not None else None,
                author=_author_login(root.get("author")),
                resolved_by=_author_login(node.get("resolvedBy")),
            ))
        return threads

    @staticmethod
    def _has_title_of(thread: ReviewThread, title: str) -> bool:
        """Return ``True`` if *thread* carries *title*, filler words aside.

        Either ``**title**`` appears in its root comment, or that comment's
        first bold block has the same :func:`_title_key`.
        """
        if not title:
            return False
        body = thread.body or ""
        if f"**{title.lower()}**" in body.lower():
            return True
        key = _title_key(title)
        return bool(key) and key == _title_key(_extract_thread_title(body) or "")

    @classmethod
    def _match_rank(
        cls, finding: ReviewFinding, thread: ReviewThread,
    ) -> tuple[bool, float, bool] | None:
        """Rank how closely *thread* raises *finding* (lowest is best), or ``None``.

        A match keeps the finding from being posted, so it is strict: the same
        path, the same title (:meth:`_has_title_of`), and, where both lines
        are known, no more than :data:`_SAME_PLACE_LINES` apart.  A reworded
        finding is left to the dedupe session; a duplicate comment costs less
        than a hidden bug.

        An outdated thread's line is the one it was posted on, which may have
        moved since, so such a thread ranks after the others.  At one distance
        an open thread ranks before a resolved one.
        """
        if thread.path != finding.file or not cls._has_title_of(thread, finding.title):
            return None
        distance = float("inf")
        if (thread.line or 0) > 0 and finding.line > 0:
            distance = abs((thread.line or 0) - finding.line)
            if distance > _SAME_PLACE_LINES:
                return None
        return thread.is_outdated, distance, thread.is_resolved

    def _holds_back(self, finding: ReviewFinding, thread: ReviewThread) -> bool:
        """Whether *thread*, which raises *finding*, may keep it from being posted.

        An open thread by someone who can't answer (:meth:`_can_answer`) may not,
        unless the reviewer has reopened it: the reply check doesn't audit such a
        thread, or its author could delete the comment it audits.  A resolved
        one may for a ``bug`` only, which reopens it.
        """
        return (
            (thread.is_resolved and finding.severity == "bug")
            or thread.author.endswith("[bot]")
            or self._can_answer(thread.author, unread=False)
            or any(
                self._is_reviewer_note(body, author, unread=False)
                for body, author in zip(thread.reply_bodies, thread.reply_authors, strict=True)
            )
        )

    def _match_findings_to_threads(
        self,
        findings: list[ReviewFinding],
        threads: list[ReviewThread],
    ) -> dict[int, ReviewThread]:
        """Map ``id(finding)`` to the thread that already raises it.

        Closest pairs first (:meth:`_match_rank`), of those where the thread may
        hold the finding back (:meth:`_holds_back`).  A thread matches one
        finding at most: a run that reports one title twice found two places,
        and one comment can't stand for both.  Pass every finding of the run,
        not a part of them: with one left out, its thread would match another.
        """
        pairs = sorted(
            (rank, f_idx, t_idx)
            for f_idx, finding in enumerate(findings)
            for t_idx, thread in enumerate(threads)
            if (rank := self._match_rank(finding, thread)) is not None and self._holds_back(finding, thread)
        )
        matches: dict[int, ReviewThread] = {}
        taken: set[int] = set()
        for _, f_idx, t_idx in pairs:
            key = id(findings[f_idx])
            if key not in matches and t_idx not in taken:
                matches[key] = threads[t_idx]
                taken.add(t_idx)
        return matches

    @classmethod
    def _may_be_same_finding(cls, finding: ReviewFinding, thread: ReviewThread) -> bool:
        """Return ``True`` if *thread* might raise *finding*, however loosely.

        Wider than :meth:`_match_rank`: similar words are enough
        and the line is ignored.  Only for keeping a thread open, where a wrong
        match costs nothing much and a missed one could hide a real defect.
        """
        if thread.path != finding.file:
            return False
        return cls._has_title_of(thread, finding.title) or _fuzzy_title_match(
            _normalize_title(finding.title),
            _normalize_title(_extract_thread_title(thread.body or "") or ""),
        )

    def _thread_has_issue_link(self, thread: ReviewThread, *, unread: bool = False) -> bool:
        """Return ``True`` if a comment in *thread* says an issue tracks it
        (:func:`_names_issue`).

        Anyone can comment on a public repository, so it has to be by someone who
        may answer (:meth:`_can_answer`, where *unread* is explained), or the
        reviewer's reply that it opened the issue (:data:`_ESCALATION_NOTE`).  The
        reviewer's own finding never does, nor do its replies that repeat it or
        say why it is fixed: an issue named there is part of the defect.
        """
        return any(
            _names_issue(body) and (
                (author.endswith("[bot]") and _ESCALATION_NOTE in body)
                or self._can_answer(author, unread=unread)
            )
            for body, author in zip(
                (thread.body or "", *thread.reply_bodies), (thread.author, *thread.reply_authors), strict=True,
            )
            if not _AI_FINDING_RE.match(body)
            and not body.startswith(_REVIEWER_NOTE_MARKERS)
        )

    def _should_reopen(self, finding: ReviewFinding, thread: ReviewThread) -> bool:
        """Return ``True`` when *finding* re-raises *thread* and should reopen it.

        The thread must be resolved without an issue link (a linked issue
        already tracks it), and the finding must be a ``bug`` — nits and
        suggestions on a resolved thread are left alone.  An answer that still
        counts (:meth:`_answer_stands`) keeps it shut too, and so does a settled
        dispute (:meth:`_dispute_settled`).
        """
        return (
            thread.is_resolved
            and finding.severity == "bug"
            and not self._thread_has_issue_link(thread)
            and not self._answer_stands(thread)
            and not self._dispute_settled(thread)
        )

    def _dispute_settled(self, thread: ReviewThread) -> bool:
        """Whether resolved *thread* is shut because its finding was disputed.

        Either the reviewer accepted the dispute, or it didn't and someone who may
        answer overruled it by resolving the thread.  If someone unresolved it
        since, resolving it again takes the reviewer or someone who may answer
        (:meth:`_resolver_counts`).  A later "fixed", "tracked"
        or "reopened" by someone who may answer ends that: a bug found again is
        then news.  The reviewer's reply has to follow a dispute by someone who
        may answer, and be by a bot or someone who may answer: a copy on a thread
        made to look like a finding would hide the bug.
        """
        replies = list(zip(thread.reply_bodies, thread.reply_authors, strict=True))
        own = self._reviewer_login(thread)
        for idx, (body, author) in reversed(list(enumerate(replies))):
            if body.startswith(_REVIEWER_NOTE_MARKERS):
                if not (
                    author == _REVIEWER_LOGIN or (author == own and own.endswith("[bot]"))
                    or self._can_answer(author, unread=False)
                ):
                    continue
                return self._dispute_in(replies[:idx]) is not None and (
                    (
                        body.startswith(_DISPUTE_ACCEPTED_MARKER)
                        and self._resolver_counts(thread, unread=False)
                    )
                    or (
                        body.startswith(_DISPUTE_REJECTED_MARKER)
                        and self._can_answer(thread.resolved_by, unread=False)
                    )
                )
            if (_read_reply(body) == REPLY_REOPENS or _states_change(body)) and self._can_answer(author, unread=True):
                return False
        return False

    def _answer_stands(self, thread: ReviewThread) -> bool:
        """Whether resolved *thread* was answered before someone who can't answer
        resolved it.

        Their resolving it counts for nothing, so the thread is to be treated as
        the open one it was: reopening it would undo the answer.
        """
        if self._resolver_counts(thread, unread=True):
            return False
        try:
            return self._is_audited(thread) and self._unanswered_reason(thread) is None
        except GitHubError:
            return False

    def _reopen_thread(
        self,
        pr_number: int,
        finding: ReviewFinding,
        thread: ReviewThread,
    ) -> bool:
        """Reply on resolved *thread* that *finding*'s defect persists, then unresolve it.

        Returns ``False`` if GitHub refused either: the reply-coverage gate
        then takes the thread for answered, so the caller posts the finding.
        """
        logger.info(
            "Replying to thread for '%s' in %s — defect persists; unresolving",
            finding.title, finding.file,
        )
        reply_body = (
            f"{_DEFECT_PERSISTS_MARKER} in the current PR:\n\n"
            + self._format_finding_body(finding)
        )
        replied = self._host.reply_to_review_comment(
            pr_number, thread.comment_id, reply_body,
        ) is not False
        if not self._host.unresolve_review_thread(thread.thread_id):
            logger.warning(
                "Replied on resolved thread for '%s' in %s but could not "
                "unresolve it; posting the finding as a new comment",
                finding.title, finding.file,
            )
            return False
        return replied

    def _categorize_by_thread_state(
        self,
        pr_number: int,
        findings: list[ReviewFinding],
        threads: list[ReviewThread] | None = None,
        matches: dict[int, ReviewThread] | None = None,
    ) -> tuple[
        list[ReviewFinding],
        list[ReviewFinding],
        list[tuple[ReviewFinding, ReviewThread]],
    ]:
        """Split *findings* into ``(new, skip, reopen)`` based on thread state.

        * **new** — no matching thread; post as new inline comment.
        * **skip** — matching thread is unresolved, or resolved and not to be
          reopened.
        * **reopen** — matching thread is resolved without an issue link and
          the finding is a bug (defect persists after a code-fix attempt;
          :meth:`_should_reopen`); posting replies on it and unresolves it.

        If *threads* is ``None`` the helper fetches them itself; callers that
        already hold a parsed list (e.g. :meth:`post_review`) pass it in to
        avoid a duplicate GraphQL round-trip.  *matches* is needed when
        *findings* is only part of the run's
        (:meth:`_match_findings_to_threads`).
        """
        if threads is None:
            raw = self._host.get_pr_review_threads(pr_number)
            if not raw:
                return (findings, [], [])
            threads = self._parse_review_threads(raw)
        elif not threads:
            return (findings, [], [])
        new: list[ReviewFinding] = []
        skip: list[ReviewFinding] = []
        reopen: list[tuple[ReviewFinding, ReviewThread]] = []
        if matches is None:
            matches = self._match_findings_to_threads(findings, threads)

        for finding in findings:
            thread = matches.get(id(finding))
            if thread is None:
                new.append(finding)
            elif not thread.is_resolved:
                logger.info(
                    "Skipping finding '%s' in %s — already commented (unresolved)",
                    finding.title, finding.file,
                )
                skip.append(finding)
            elif self._should_reopen(finding, thread):
                reopen.append((finding, thread))
            else:
                # Resolved with an issue link or a standing answer, or a
                # nit/suggestion: only bug-severity findings reopen a resolved
                # thread.
                logger.info(
                    "Skipping %s '%s' in %s — resolved thread (%s)",
                    finding.severity, finding.title, finding.file,
                    "issue link or answer" if finding.severity == "bug" else "not a bug",
                )
                skip.append(finding)

        return (new, skip, reopen)

    # ------------------------------------------------------------------
    # Diff processing
    # ------------------------------------------------------------------

    def _fit_diff(self, diff: str) -> tuple[str, Unreviewed]:
        """Cut *diff* to the token budget; return it and the files that lost text.

        Splits on ``diff --git`` boundaries, removes known noisy files,
        and drops the largest chunks until under *max_diff_chars*.
        """
        chunks = split_file_chunks(diff)
        files = [c for c in chunks if not is_noise_chunk(c)]

        # A budget of zero or less means no diff content should be returned.
        if diff and self._max_diff_chars <= 0:
            return omitted_note(len(chunks)), Unreviewed(
                omitted=tuple(file_name(c) for c in files),
            )

        # Limit file count
        kept = list(range(len(files)))[: self._max_files]

        # Shrink by removing largest chunks until under limit
        while sum(len(files[i]) for i in kept) > self._max_diff_chars and len(kept) > 1:
            kept.remove(max(kept, key=lambda i: len(files[i])))

        omitted = tuple(file_name(c) for i, c in enumerate(files) if i not in kept)
        cut: tuple[str, ...] = ()
        result = "".join(files[i] for i in kept)
        # If a single remaining file still exceeds the budget, hard-truncate it.
        if len(kept) == 1 and len(result) > self._max_diff_chars:
            result = result[:self._max_diff_chars] + "\n[truncated]\n"
            cut = (file_name(files[kept[0]]),)
        if omitted:
            result += omitted_note(len(omitted))
        return result, Unreviewed(omitted=omitted, cut=cut)

    def _truncate_diff(self, diff: str) -> str:
        """Return *diff* cut to the token budget (see :meth:`_fit_diff`)."""
        return self._fit_diff(diff)[0]

    @staticmethod
    def _parse_diff_lines(diff: str) -> dict[str, set[int]]:
        """Parse a unified diff to find commentable line numbers per file.

        Returns a mapping of file path to the set of line numbers (in the
        new version of the file) that appear in diff hunks — these are the
        lines GitHub allows inline review comments on.
        """
        result: dict[str, set[int]] = {}
        current_file: str | None = None
        new_line = 0

        for raw_line in diff.splitlines():
            # Detect file header: "diff --git a/old b/new" or "+++ b/path"
            if raw_line.startswith("+++ "):
                if raw_line.startswith("+++ b/"):
                    current_file = raw_line[6:]
                    result.setdefault(current_file, set())
                else:
                    # Deleted file (+++ /dev/null) — clear current_file so
                    # subsequent hunk lines are not attributed to a wrong file.
                    current_file = None
                continue

            # Hunk header: @@ -old_start,old_count +new_start,new_count @@
            hunk_match = re.match(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", raw_line)
            if hunk_match:
                new_line = int(hunk_match.group(1))
                continue

            # Skip inter-file diff metadata that appears between hunks
            if raw_line.startswith(("diff ", "index ", "old mode", "new mode",
                                     "new file mode", "deleted file mode",
                                     "similarity index", "rename from",
                                     "rename to", "Binary files",
                                     "\\ No newline")):
                continue

            if current_file is None:
                continue

            if raw_line.startswith("+"):
                # Added line — commentable
                result[current_file].add(new_line)
                new_line += 1
            elif raw_line.startswith("-"):
                # Deleted line — doesn't increment new_line
                pass
            else:
                # Context line — also commentable, increments new_line
                result[current_file].add(new_line)
                new_line += 1

        return result

    # ------------------------------------------------------------------
    # Review execution
    # ------------------------------------------------------------------

    async def _ask(self, prompt: str, key: str, result: ReviewResult) -> dict[str, Any]:
        """Run *prompt* in a fresh session and return its JSON answer.

        An answer that is unreadable or does not fit (:func:`_answer_problem`)
        is asked for once more, in another fresh session; a second one raises
        :class:`AnswerError`, after logging the findings in it that were fit to
        post.  Usage is added to *result*'s totals.
        """
        problem: str | None = None
        data: Any = None
        for attempt in (1, 2):
            sdk_result = await query(prompt=prompt, options=_review_query_options(self.stats))
            self._absorb(result, ReviewResult(
                tokens_used=sdk_result.usage.total_tokens,
                cost_usd=sdk_result.usage.total_cost_usd,
            ))
            try:
                data = sdk_result.parse_json()
            except ValueError:
                data = None
            problem = _answer_problem(data, key)
            if problem is None:
                return data  # type: ignore[no-any-return]
            logger.warning(
                "Claude's answer is not the %s JSON asked for (attempt %d of 2): %s",
                key, attempt, problem,
            )
        items = data.get("findings") if isinstance(data, dict) and key == "findings" else None
        for item in items if isinstance(items, list) else []:
            if _finding_problem(item) is None:
                logger.error(
                    "Not posted: [%s] %s:%s — %s: %s", item.get("severity"),
                    item["file"], item.get("line"), item["title"], item.get("description"),
                )
        raise AnswerError(f"Claude's answer was not the {key} JSON asked for, twice: {problem}")

    async def review(self, pr_number: int) -> ReviewResult:
        """Run the AI code review and return structured findings.

        With ``max_shards`` > 1 and a diff that does not fit one shard
        (:func:`~answerable.shard.plan_shards`), the diff is reviewed in parts
        by :meth:`_review_sharded` instead of being truncated.
        """
        diff = self.get_pr_diff(pr_number)
        if not diff.strip():
            return ReviewResult(summary="No changes to review.")

        info = self.get_pr_info(pr_number)
        if self._max_shards > 1:
            plan = plan_shards(
                diff,
                max_diff_chars=self._max_diff_chars,
                max_files=self._max_files,
                max_shards=self._max_shards,
            )
            if len(plan.shards) > 1:
                return await self._review_sharded(pr_number, diff, info, plan)

        truncated_diff, unreviewed = self._fit_diff(diff)

        prompt = CODE_REVIEW_PROMPT.format(
            pr_title=info["title"],
            pr_body=info["body"] or "(no description)",
            diff=truncated_diff,
        )

        result = ReviewResult(diff=diff, unreviewed=unreviewed)
        data = await self._ask(prompt, "findings", result)
        result.findings, result.summary = self._parse_review_data(data)
        if self._verify_findings and result.findings:
            await self._verify(result, info, truncated_diff)
        if self._dedupe_findings and result.findings:
            await self._dedupe(pr_number, result)
        if self._resolve_fixed:
            await self._check_fixed(pr_number, result, info, truncated_diff)
        return result

    @staticmethod
    def _parse_review_data(data: dict[str, Any]) -> tuple[list[ReviewFinding], Any]:
        """Normalise review JSON that has no :func:`_answer_problem` into ``(findings, summary)``."""
        findings: list[ReviewFinding] = []
        for item in data["findings"]:
            try:
                line_no = int(item.get("line", 0))
            except (TypeError, ValueError):
                line_no = 0
            if line_no < 0:
                line_no = 0
            raw_severity = item.get("severity") or "suggestion"
            if raw_severity not in ("bug", "suggestion", "nit"):
                raw_severity = "suggestion"
            findings.append(ReviewFinding(
                file=item["file"],
                line=line_no,
                severity=raw_severity,
                title=item["title"],
                description=item.get("description") or "",
                fix_plan=item.get("fix_plan") or "",
                suggested_code=item.get("suggested_code"),
            ))
        return findings, data.get("summary", "")

    @staticmethod
    def _absorb(target: ReviewResult, source: ReviewResult) -> None:
        """Add *source*'s usage and unusable passes to *target*'s.

        Cost stays ``None`` if both are.
        """
        target.unusable.extend(u for u in source.unusable if u not in target.unusable)
        target.tokens_used += source.tokens_used
        if source.cost_usd is not None:
            target.cost_usd = (target.cost_usd or 0.0) + source.cost_usd

    async def _review_sharded(
        self,
        pr_number: int,
        diff: str,
        info: dict[str, str],
        plan: ShardPlan,
    ) -> ReviewResult:
        """Review *diff* as the shards of *plan*, one concurrent query each.

        Each shard's diff is prefixed with :func:`~answerable.shard.shard_header`
        so the reviewer knows the rest of the PR is reviewed separately.  A
        shard whose query raises, or whose answer is unusable twice, fails the
        whole review.  Findings keep
        shard order, then in-shard order.  Verification and the fix check run
        per shard against that shard's diff; dedupe runs once over all
        findings.  ``result.diff`` is the full diff.
        """
        texts = [shard_header(plan, i) + text for i, text in enumerate(plan.shards)]
        result = ReviewResult(
            diff=diff, unreviewed=Unreviewed(omitted=plan.omitted_files, cut=plan.cut_files),
        )
        answers = await asyncio.gather(*(
            self._ask(
                CODE_REVIEW_PROMPT.format(
                    pr_title=info["title"],
                    pr_body=info["body"] or "(no description)",
                    diff=text,
                ),
                "findings", result,
            )
            for text in texts
        ))

        per_shard: list[list[ReviewFinding]] = []
        summaries: list[str] = []
        for idx, data in enumerate(answers):
            findings, summary = self._parse_review_data(data)
            per_shard.append(findings)
            summaries.append(f"Part {idx + 1} of {len(texts)}: {summary}")
        result.summary = "\n\n".join(summaries)
        result.findings = [f for shard in per_shard for f in shard]

        if self._verify_findings and result.findings:
            verified = [ReviewResult(findings=f) for f in per_shard]
            await asyncio.gather(*(
                self._verify(part, info, text)
                for part, text in zip(verified, texts, strict=True)
                if part.findings
            ))
            result.findings = []
            for part in verified:
                result.findings.extend(part.findings)
                result.refuted.extend(part.refuted)
                result.revised.extend(part.revised)
                self._absorb(result, part)
        if self._dedupe_findings and result.findings:
            await self._dedupe(pr_number, result)
        if self._resolve_fixed:
            await self._check_fixed(
                pr_number, result, info, texts[0],
                shards=list(zip(texts, plan.files, strict=True)),
            )
        return result

    # ------------------------------------------------------------------
    # Dedupe against existing PR feedback (fresh session)
    # ------------------------------------------------------------------

    @staticmethod
    def _clip(text: str, limit: int) -> str:
        text = text.strip()
        if len(text) <= limit:
            return text
        return text[:limit] + f"\n[… clipped, {len(text)} chars total]"

    def _collect_existing_feedback(
        self,
        pr_number: int,
        threads: list[ReviewThread],
    ) -> list[tuple[str, str, str]]:
        """Return ``(id, label, text)`` for every piece of feedback on the PR.

        Covers inline review threads (any author, any state — root plus
        replies), submitted review bodies (earlier runs' summaries and overflow
        lists, other agents' review summaries), and PR conversation comments.
        Empty bodies are skipped.  Every item is clipped to
        :data:`_DEDUPE_ITEM_CHARS`.
        """
        items: list[tuple[str, str, str]] = []
        for idx, thread in enumerate(threads):
            state = [
                s for s, on in (("resolved", thread.is_resolved), ("outdated", thread.is_outdated)) if on
            ] or ["open"]
            where = f"{thread.path}:{thread.line}" if thread.line else thread.path or "(no path)"
            by = f" by @{thread.author}" if thread.author else ""
            label = f"review thread on {where}{by} ({', '.join(state)})"
            parts = [thread.body or ""]
            parts.extend(f"Reply: {r}" for r in thread.reply_bodies if r.strip())
            text = "\n\n".join(p for p in parts if p.strip())
            if text:
                items.append((f"T{idx}", label, self._clip(text, _DEDUPE_ITEM_CHARS)))
        for idx, body in enumerate(self._host.get_pr_review_bodies(pr_number)):
            if body.strip():
                items.append((f"R{idx}", "review summary", self._clip(body, _DEDUPE_ITEM_CHARS)))
        for idx, body in enumerate(self._host.get_pr_comment_bodies(pr_number)):
            if body.strip():
                items.append((f"C{idx}", "conversation comment", self._clip(body, _DEDUPE_ITEM_CHARS)))
        return items

    @staticmethod
    def _format_existing_feedback(items: list[tuple[str, str, str]]) -> str:
        """Render *items* for the dedupe prompt within :data:`_DEDUPE_TOTAL_CHARS`."""
        blocks: list[str] = []
        total = 0
        for item_id, label, text in items:
            block = f"### {item_id} — {label}\n{text}"
            if total + len(block) > _DEDUPE_TOTAL_CHARS and blocks:
                omitted = len(items) - len(blocks)
                logger.warning(
                    "Dedupe context budget reached; omitting %d of %d existing item(s)",
                    omitted, len(items),
                )
                blocks.append(f"[{omitted} more existing item(s) omitted due to size limits]")
                break
            blocks.append(block)
            total += len(block)
        return "\n\n".join(blocks)

    @staticmethod
    def _parse_duplicates(data: Any, valid_ids: set[str]) -> dict[int, tuple[str, str]]:
        """Map finding id → ``(existing id, reason)`` from the dedupe JSON.

        An entry whose finding id is not an integer, or whose ``existing`` id
        does not name an item that was actually shown, is skipped — the
        finding is then kept.  The first entry for a finding id wins.
        """
        if isinstance(data, dict):
            items = data.get("duplicates") or []
        elif isinstance(data, list):
            items = data
        else:
            items = []
        result: dict[int, tuple[str, str]] = {}
        if not isinstance(items, list):
            return result
        for item in items:
            if not isinstance(item, dict):
                continue
            raw_id = item.get("id")
            if isinstance(raw_id, bool):
                continue
            try:
                idx = int(raw_id)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                continue
            existing = str(item.get("existing") or "").strip()
            if existing not in valid_ids:
                continue
            result.setdefault(idx, (existing, str(item.get("reason") or "").strip()))
        return result

    async def _dedupe(self, pr_number: int, result: ReviewResult) -> None:
        """Drop findings that repeat feedback already on the PR.

        Runs in its own fresh :func:`query` session, sharing no context with
        the review or verification sessions.  It sees the new findings and
        every existing piece of PR feedback — inline threads from any author
        in any state, review summaries, and conversation comments — and lists
        the findings that repeat an existing item.  Those move from
        ``result.findings`` to ``result.duplicates``.

        Findings the deterministic title matcher already ties to a review
        thread (:meth:`_match_findings_to_threads`) are not sent: posting routes
        those through the skip / defect-persists / dispute-escalation paths in
        :meth:`post_review`, which must keep seeing them.  A merely similar
        title is not enough for that matcher, so a reworded finding is this
        session's to judge, and one it calls a repeat of a disputed thread is
        dropped rather than escalated.

        A ``bug`` that repeats a *resolved* thread without an issue link (by any
        author) means that thread's defect is still present, so it goes to
        ``result.persisting`` instead, and posting replies on the thread and
        unresolves it — the same rule :meth:`_categorize_by_thread_state`
        applies to the reviewer's own threads.  At most one finding reopens a
        given thread; any further match is a plain duplicate.

        A ``bug`` is dropped only when the item it repeats still carries the
        defect: an open thread, an issue-linked one, or one being reopened.
        A bug repeating a review summary or conversation comment — which can
        neither be reopened nor gate the merge — or an open thread that can't
        hold it back (:meth:`_holds_back`) stays in ``result.findings``
        and goes on to posting, where an existing thread or a tracking issue
        can still hold it back.

        Fails open: a failed fetch or query, an unusable answer, or a
        duplicate citing an unknown existing item keeps the finding.  An
        answer unusable twice is also recorded in ``result.unusable``.
        """
        try:
            raw_threads = self._host.get_pr_review_threads(pr_number)
            threads = self._parse_review_threads(raw_threads) if raw_threads else []
            matches = self._match_findings_to_threads(result.findings, threads)
            candidates = [
                (idx, f) for idx, f in enumerate(result.findings)
                if id(f) not in matches
            ]
            if not candidates:
                return
            existing = self._collect_existing_feedback(pr_number, threads)
        except Exception:
            logger.warning(
                "Failed to fetch existing PR feedback for dedupe; keeping all "
                "%d finding(s)", len(result.findings), exc_info=True,
            )
            return
        if not existing:
            return

        prompt = DEDUPE_FINDINGS_PROMPT.format(
            findings=self._format_findings_for_verification([f for _, f in candidates]),
            existing=self._format_existing_feedback(existing),
        )
        try:
            data = await self._ask(prompt, "duplicates", result)
        except DisallowedToolError:
            raise
        except Exception as exc:
            logger.warning(
                "Dedupe session failed; keeping all %d finding(s)",
                len(result.findings), exc_info=True,
            )
            if isinstance(exc, AnswerError):
                result.unusable.append("dedupe")
            return

        labels = {item_id: f"{item_id} ({label})" for item_id, label, _ in existing}
        duplicates = self._parse_duplicates(data, set(labels))
        drop: dict[int, tuple[str, str]] = {}
        for local_idx, (global_idx, _) in enumerate(candidates):
            if local_idx in duplicates:
                drop[global_idx] = duplicates[local_idx]

        thread_by_item = {f"T{idx}": t for idx, t in enumerate(threads)}
        reopening: set[str] = set()
        kept: list[ReviewFinding] = []
        for idx, finding in enumerate(result.findings):
            if idx not in drop:
                kept.append(finding)
                continue
            existing_id, reason = drop[idx]
            thread = thread_by_item.get(existing_id)
            if (
                thread is not None
                and self._should_reopen(finding, thread)
                and thread.thread_id not in reopening
            ):
                # The verified defect repeats a resolved thread: it is still
                # there, so posting reopens that thread rather than staying
                # silent about it.
                reopening.add(thread.thread_id)
                logger.info(
                    "Dedupe matched %s '%s' in %s:%d to resolved %s — defect "
                    "persists: %s",
                    finding.severity, finding.title, finding.file, finding.line,
                    labels[existing_id], reason or "(no reason given)",
                )
                result.persisting.append(PersistingFinding(
                    finding=finding, thread=thread,
                    existing=labels[existing_id], reason=reason,
                ))
                continue
            if finding.severity == "bug" and (
                thread is None or not self._holds_back(finding, thread)
            ):
                # A review summary or conversation comment can't be reopened
                # and nothing gates on it, nor on an outsider's open thread, so
                # dropping a verified bug that repeats one would let a
                # still-present defect pass the run.
                # Post it instead.
                logger.info(
                    "Dedupe matched bug '%s' in %s:%d to %s, which cannot hold "
                    "it — posting it anyway: %s",
                    finding.title, finding.file, finding.line,
                    labels[existing_id], reason or "(no reason given)",
                )
                kept.append(finding)
                continue
            logger.info(
                "Dedupe dropped %s '%s' in %s:%d — repeats %s: %s",
                finding.severity, finding.title, finding.file, finding.line,
                labels[existing_id], reason or "(no reason given)",
            )
            result.duplicates.append(DuplicateFinding(
                finding=finding, existing=labels[existing_id], reason=reason,
                thread=thread,
            ))
        result.findings = kept

    # ------------------------------------------------------------------
    # Resolve threads whose defect is fixed (fresh session)
    # ------------------------------------------------------------------

    def _is_reviewer_note(self, body: str, author: str, *, unread: bool | None = None) -> bool:
        """Whether *body* is one of the reviewer's own replies
        (:data:`_REVIEWER_NOTE_MARKERS`).

        Anyone can copy one, so it has to be by a bot or someone who may answer
        (:meth:`_can_answer`, where *unread* is explained).
        """
        return body.startswith(_REVIEWER_NOTE_MARKERS) and (
            author.endswith("[bot]") or self._can_answer(author, unread=unread)
        )

    def _last_reviewer_marker(self, thread: ReviewThread) -> str | None:
        """Return the marker opening the reviewer's latest reply on *thread*.

        Only the reviewer's own replies (:data:`_REVIEWER_NOTE_MARKERS`) count, but
        not "dispute not accepted": it leaves the thread as the one before it did.
        ``None`` when *thread* carries none.
        """
        replies = list(zip(thread.reply_bodies, thread.reply_authors, strict=True))
        for body, author in reversed(replies):
            if not body.startswith(_DISPUTE_REJECTED_MARKER) and self._is_reviewer_note(body, author, unread=False):
                return next(m for m in _REVIEWER_NOTE_MARKERS if body.startswith(m))
        return None

    def _standing_dispute(self, thread: ReviewThread) -> str | None:
        """Return the reply that answers *thread* by disputing it
        (:func:`_states_dispute`), or ``None``.

        That is the newest reply that says something by someone who may answer, as
        in :meth:`_unanswered_reason`, so a dispute is judged once: the reviewer's
        own reply comes after it.  ``None`` too if it can't be read whether that
        person may answer: an older dispute may not stand any more.
        """
        return self._dispute_in(list(zip(thread.reply_bodies, thread.reply_authors, strict=True)))

    def _dispute_in(self, replies: list[tuple[str, str]]) -> str | None:
        """:meth:`_standing_dispute` after *replies*, as ``(body, author)``."""
        for body, author in reversed(replies):
            if self._is_reviewer_note(body, author, unread=True):
                return None
            said = REPLY_NO_ANSWER if body.startswith(_REVIEWER_NOTE_MARKERS) else _read_reply(body)
            if said in (REPLY_ANSWERS, REPLY_REOPENS) and self._can_answer(author, unread=True):
                readable = self._can_answer(author, unread=False)
                return body if readable and said == REPLY_ANSWERS and _states_dispute(body) else None
        return None

    def _dispute_to_judge(self, thread: ReviewThread) -> str | None:
        """Return the dispute on open *thread* that the fix check is to judge, or ``None``.

        Unlike :meth:`_is_fix_candidate`, also on a thread someone unresolved
        after the reviewer had resolved it: the dispute is newer.  One too long to
        show whole (:data:`_DISPUTE_CHARS`) stands unjudged.
        """
        if (
            thread.is_resolved or not thread.thread_id
            or not (_AI_FINDING_RE.match(thread.body or "") or self._last_reviewer_marker(thread))
            or self._thread_has_issue_link(thread, unread=True)
        ):
            return None
        dispute = self._standing_dispute(thread)
        return dispute if dispute and len(dispute) <= _DISPUTE_CHARS else None

    def _is_fix_candidate(self, thread: ReviewThread) -> bool:
        """Return ``True`` if *thread* may be resolved once its defect is fixed.

        The thread must be unresolved and carry no issue link (an issue tracks
        it then, and closing that issue is a person's call).  It must also be
        the reviewer's to close:

        * its root is one of the reviewer's findings (:data:`_AI_FINDING_RE`),
          and the reviewer has not already resolved it once — if its latest
          reviewer reply is the "resolved automatically" or "dispute accepted"
          one, someone unresolved it since, and that decision stands; or
        * its root is someone else's, but the reviewer's latest reply on it is
          the "defect persists" one: the reviewer reopened it, so it may
          resolve it again once the defect is gone.

        "Dispute not accepted" changes neither (:meth:`_last_reviewer_marker`).
        """
        if (
            thread.is_resolved or not thread.thread_id
            or self._thread_has_issue_link(thread, unread=True)
        ):
            return False
        last = self._last_reviewer_marker(thread)
        if _AI_FINDING_RE.match(thread.body or ""):
            return last not in (_AUTO_RESOLVED_MARKER, _DISPUTE_ACCEPTED_MARKER)
        return last == _DEFECT_PERSISTS_MARKER

    def _claimed_thread_ids(
        self,
        findings: list[ReviewFinding],
        threads: list[ReviewThread],
        duplicates: list[DuplicateFinding] | None = None,
        persisting: list[PersistingFinding] | None = None,
    ) -> set[str]:
        """Return the IDs of threads this run's findings say are still broken.

        Such a thread may describe a defect the reviewer just found again, so
        it must not be resolved as fixed.  It is the thread a finding matches
        (:meth:`_match_findings_to_threads`) or, for a finding with no match,
        every one with a similar title (:meth:`_may_be_same_finding`), plus
        any the dedupe session matched a finding to.
        """
        duplicates = duplicates or []
        raised = [*findings, *(dup.finding for dup in duplicates)]
        matches = self._match_findings_to_threads(raised, threads)
        ids = {t.thread_id for t in matches.values()}
        unmatched = [f for f in raised if id(f) not in matches]
        ids.update(
            t.thread_id for t in threads
            if any(self._may_be_same_finding(f, t) for f in unmatched)
        )
        ids.update(dup.thread.thread_id for dup in duplicates if dup.thread is not None)
        ids.update(p.thread.thread_id for p in persisting or [])
        return ids

    def _format_fix_candidates(
        self, threads: list[ReviewThread], disputes: dict[str, str] | None = None, key: str = "",
    ) -> tuple[str, list[ReviewThread]]:
        """Render *threads* for the fix-check prompt; return the text and those shown.

        *disputes* maps thread IDs to the dispute to judge
        (:meth:`_dispute_to_judge`), shown apart from the other replies under a
        heading with *key*, which nobody who comments can know.
        Thread ``n`` in the text is ``shown[n]``.  Each thread is clipped to
        :data:`_DEDUPE_ITEM_CHARS` and the whole list to
        :data:`_DEDUPE_TOTAL_CHARS`; threads past the budget are left out and
        stay open.
        """
        blocks: list[str] = []
        shown: list[ReviewThread] = []
        total = 0
        for thread in threads:
            where = f"{thread.path}:{thread.line}" if thread.line else thread.path or "(no path)"
            state = " (outdated)" if thread.is_outdated else ""
            parts = [thread.body or ""]
            dispute = (disputes or {}).get(thread.thread_id)
            parts.extend(f"Reply: {r}" for r in thread.reply_bodies if r.strip() and r != dispute)
            text = self._clip("\n\n".join(p for p in parts if p.strip()), _DEDUPE_ITEM_CHARS)
            if dispute:
                text += f"\n\n#### Dispute of thread {len(shown)} [{key}]\n{dispute.strip()}"
            block = f"### Thread {len(shown)} — {where}{state}\n{text}"
            if total + len(block) > _DEDUPE_TOTAL_CHARS and shown:
                logger.warning(
                    "Fix-check context budget reached; leaving %d of %d open "
                    "thread(s) unchecked",
                    len(threads) - len(shown), len(threads),
                )
                break
            blocks.append(block)
            shown.append(thread)
            total += len(block)
        return "\n\n".join(blocks), shown

    @staticmethod
    def _parse_fix_verdicts(data: Any) -> dict[int, tuple[str, str]]:
        """Map thread id → ``(verdict, reason)`` from the fix-check JSON.

        Entries that are not dicts, carry a non-integer id, or name a verdict
        not in :data:`_FIX_VERDICTS` are skipped; the first verdict for an id wins.
        """
        if isinstance(data, dict):
            items = data.get("verdicts") or []
        elif isinstance(data, list):
            items = data
        else:
            items = []
        verdicts: dict[int, tuple[str, str]] = {}
        if not isinstance(items, list):
            return verdicts
        for item in items:
            if not isinstance(item, dict):
                continue
            raw_id = item.get("id")
            if isinstance(raw_id, bool):
                continue
            try:
                idx = int(raw_id)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                continue
            verdict = str(item.get("verdict") or "").strip().lower()
            if verdict not in _FIX_VERDICTS:
                continue
            verdicts.setdefault(idx, (verdict, str(item.get("reason") or "").strip()))
        return verdicts

    async def _check_fixed(
        self,
        pr_number: int,
        result: ReviewResult,
        info: dict[str, str],
        truncated_diff: str,
        shards: list[tuple[str, frozenset[str]]] | None = None,
    ) -> None:
        """Find open review threads whose defect the current code no longer has.

        Runs in its own fresh :func:`query` session, sharing no context with
        the review, verification or dedupe sessions.  It sees the PR, the same
        truncated diff, and every open thread :meth:`_is_fix_candidate`
        accepts, except threads this run's findings match
        (:meth:`_claimed_thread_ids`): the reviewer just found those defects
        again.  It reads the current code with the same read-only tools and
        answers one of :data:`_FIX_VERDICTS` per thread.  Threads
        answered ``fixed`` with a reason go to ``result.fixed``, and
        :meth:`post_review` resolves them.

        A thread answered by a dispute (:meth:`_standing_dispute`) also has that
        judged, even if this run's findings match it: the review may have found
        the defect again without knowing the reason.  It can't be called fixed
        then.  ``dispute_right`` puts it in ``result.fixed`` too and
        ``dispute_wrong`` in ``result.rejected``; any other verdict lets the
        dispute stand.

        Fails closed, since a wrongly resolved thread hides a real defect: a
        failed fetch or query, an unusable answer, a missing verdict, or
        a ``fixed`` verdict without a reason leaves the thread open.  An answer
        unusable twice is also recorded in ``result.unusable``.  Usage is
        added to the result's totals.

        With *shards* (``(diff, files)`` per part of a sharded review), one
        session runs per shard, concurrently, each seeing that shard's diff
        and the candidates routed to it: a thread goes to the first shard
        whose diff shows its path at its line, else the first shard holding
        its path (a file split by hunk spans several), else the first shard.
        A shard with no candidates makes no call.  *truncated_diff* is then unused.
        """
        try:
            raw_threads = self._host.get_pr_review_threads(pr_number)
            threads = self._parse_review_threads(raw_threads) if raw_threads else []
        except Exception:
            logger.warning(
                "Failed to fetch review threads for the fix check; resolving none",
                exc_info=True,
            )
            return
        claimed = self._claimed_thread_ids(
            result.findings, threads, result.duplicates, result.persisting,
        )
        disputes = {t.thread_id: d for t in threads if (d := self._dispute_to_judge(t)) is not None}
        fixable = {t.thread_id for t in threads if t.thread_id not in claimed and self._is_fix_candidate(t)}
        candidates = [t for t in threads if t.thread_id in fixable or t.thread_id in disputes]
        if not candidates:
            return
        if shards is None:
            await self._check_fixed_candidates(result, info, truncated_diff, candidates, disputes, fixable)
            return

        lines = [self._parse_diff_lines(shard_diff) for shard_diff, _ in shards]
        routed: list[list[ReviewThread]] = [[] for _ in shards]
        for thread in candidates:
            holding = [i for i, (_, files) in enumerate(shards) if thread.path in files]
            idx = next(
                (i for i in holding if thread.line in lines[i].get(thread.path, ())),
                holding[0] if holding else 0,
            )
            routed[idx].append(thread)
        parts = [ReviewResult() for _ in shards]
        await asyncio.gather(*(
            self._check_fixed_candidates(part, info, shard_diff, threads, disputes, fixable)
            for part, (shard_diff, _), threads in zip(parts, shards, routed, strict=True)
            if threads
        ))
        for part in parts:
            result.fixed.extend(part.fixed)
            result.rejected.extend(part.rejected)
            self._absorb(result, part)

    async def _check_fixed_candidates(
        self,
        result: ReviewResult,
        info: dict[str, str],
        truncated_diff: str,
        candidates: list[ReviewThread],
        disputes: dict[str, str],
        fixable: set[str],
    ) -> None:
        """Run one fix-check session over *candidates* against *truncated_diff*.

        See :meth:`_check_fixed`; settled threads and usage go to *result*.
        Those not in *fixable* are there for their dispute only.
        """
        key = secrets.token_hex(4)
        thread_text, shown = self._format_fix_candidates(candidates, disputes, key)
        prompt = FIX_CHECK_PROMPT.format(
            pr_title=info["title"],
            pr_body=info["body"] or "(no description)",
            diff=truncated_diff,
            threads=thread_text,
            dispute_key=key,
        )
        try:
            verdicts = self._parse_fix_verdicts(await self._ask(prompt, "verdicts", result))
        except DisallowedToolError:
            raise
        except Exception as exc:
            logger.warning(
                "Fix-check session failed; leaving all %d open thread(s) open",
                len(shown), exc_info=True,
            )
            if isinstance(exc, AnswerError):
                result.unusable.append("fix check")
            return

        for idx, thread in enumerate(shown):
            where = f"{thread.path}:{thread.line}" if thread.line else thread.path
            title = _extract_thread_title(thread.body or "") or "(untitled)"
            verdict, reason = verdicts.get(idx, ("", ""))
            disputed = verdict.startswith("dispute_") and thread.thread_id in disputes
            if not disputed and (verdict != "fixed" or thread.thread_id not in fixable):
                logger.info(
                    "Fix check left '%s' in %s open (%s)%s",
                    title, where, verdict or "no verdict",
                    f": {reason}" if reason else "",
                )
                continue
            if not reason:
                logger.warning(
                    "Fix check marked '%s' in %s %s without a reason; "
                    "leaving it open", title, where, verdict,
                )
                continue
            logger.info("Fix check found '%s' in %s %s: %s", title, where, verdict, reason)
            settled = result.rejected if verdict == "dispute_wrong" else result.fixed
            settled.append(FixedThread(thread=thread, reason=reason, disputed=disputed))

    def _resolve_fixed_threads(
        self,
        pr_number: int,
        fixed: list[FixedThread],
        threads: list[ReviewThread],
        findings: list[ReviewFinding],
    ) -> tuple[list[ReviewThread], list[ReviewThread]]:
        """Resolve each *fixed* thread that is still eligible, then reply why.

        The fix check saw the threads as they were during the review.  Each
        entry is looked up again by ID in the freshly fetched *threads* and
        skipped if it is gone, no longer :meth:`_is_fix_candidate` (resolved,
        issue-linked, or reopened after an earlier automatic resolve), matched
        by one of *findings* (unless its dispute was found right), or has replies
        it did not have when it was checked — someone may have said it is not fixed.

        The thread is resolved first and the reply posted only once that
        succeeds, so a failed resolve leaves the thread exactly as it was for
        the next run to retry.  The reply is the only record that the reviewer
        resolved the thread, which is what stops a later run from resolving it
        again after someone unresolves it.  So when the reply fails, the thread
        is unresolved again and left for the next run to retry both steps.
        Returns the threads resolved, and the threads GitHub refused to resolve
        (left open, so the caller can report them rather than pass silently).
        """
        if not fixed:
            return [], []
        by_id = {t.thread_id: t for t in threads}
        claimed = self._claimed_thread_ids(findings, threads)
        resolved: list[ReviewThread] = []
        unresolvable: list[ReviewThread] = []
        resolved_ids: set[str] = set()
        for entry in fixed:
            thread = by_id.get(entry.thread.thread_id)
            title = _extract_thread_title(entry.thread.body or "") or "(untitled)"
            if (
                thread is None
                or thread.thread_id in resolved_ids
                or not (
                    self._dispute_to_judge(thread) if entry.disputed
                    else thread.thread_id not in claimed and self._is_fix_candidate(thread)
                )
                or thread.reply_bodies != entry.thread.reply_bodies
            ):
                logger.info(
                    "Not resolving thread for '%s' in %s — it changed since "
                    "the fix check or a finding matches it",
                    title, entry.thread.path,
                )
                continue
            if not self._host.resolve_review_thread(thread.thread_id):
                logger.warning(
                    "Could not resolve fixed thread for '%s' in %s; leaving it open",
                    title, thread.path,
                )
                unresolvable.append(thread)
                continue
            opening = _DISPUTE_ACCEPTED_MARKER if entry.disputed else f"{_AUTO_RESOLVED_MARKER} in the current PR"
            reply_body = (
                f"{opening}, so this thread was resolved.\n\n"
                f"{self._clip(entry.reason, _FIX_REASON_CHARS)}"
            )
            try:
                replied = self._host.reply_to_review_comment(
                    pr_number, thread.comment_id, reply_body,
                ) is not False
            except Exception:
                logger.debug("Reply on fixed thread raised", exc_info=True)
                replied = False
            if not replied:
                # Without the marker reply a later run could not tell that the
                # reviewer resolved this thread, and would resolve it again
                # after someone unresolves it.  Undo the resolve instead.
                if self._host.unresolve_review_thread(thread.thread_id):
                    logger.warning(
                        "Could not reply on fixed thread for '%s' in %s; "
                        "unresolved it again for the next run to retry",
                        title, thread.path,
                    )
                else:
                    logger.warning(
                        "Could not reply on fixed thread for '%s' in %s, nor "
                        "unresolve it; it stays resolved without a reply",
                        title, thread.path,
                    )
                continue
            thread.reply_bodies.append(reply_body)
            thread.reply_authors.append(_REVIEWER_LOGIN)
            thread.is_resolved = True
            thread.resolved_by = _REVIEWER_LOGIN
            logger.info("Resolved fixed thread for '%s' in %s", title, thread.path)
            resolved_ids.add(thread.thread_id)
            resolved.append(thread)
        return resolved, unresolvable

    def _reject_disputes(
        self, pr_number: int, rejected: list[FixedThread], threads: list[ReviewThread],
    ) -> list[ReviewThread]:
        """Reply on each *rejected* thread why the code contradicts its dispute,
        after which that no longer counts as an answer (:meth:`_unanswered_reason`).

        Each is looked up again in the freshly fetched *threads*, as in
        :meth:`_resolve_fixed_threads`.  Returns the threads replied on; after a
        failed reply the dispute stands until the next run.
        """
        by_id = {t.thread_id: t for t in threads}
        done: list[ReviewThread] = []
        for entry in rejected:
            thread = by_id.get(entry.thread.thread_id)
            title = _extract_thread_title(entry.thread.body or "") or "(untitled)"
            if (
                thread is None
                or not self._dispute_to_judge(thread)
                or thread.reply_bodies != entry.thread.reply_bodies
            ):
                logger.info(
                    "Not replying to the dispute of '%s' in %s — the thread changed since",
                    title, entry.thread.path,
                )
                continue
            reply_body = (
                f"{_DISPUTE_REJECTED_MARKER}, so this thread needs another answer.\n\n"
                f"{self._clip(entry.reason, _FIX_REASON_CHARS)}\n\n"
                "If that is wrong, resolve the thread to overrule it, or start a new reply with "
                "`disputed:` and say what it misses."
            )
            try:
                replied = self._host.reply_to_review_comment(
                    pr_number, thread.comment_id, reply_body,
                ) is not False
            except Exception:
                logger.debug("Reply to a dispute raised", exc_info=True)
                replied = False
            if not replied:
                logger.warning(
                    "Could not reply to the dispute of '%s' in %s; it stands until the next run",
                    title, thread.path,
                )
                continue
            thread.reply_bodies.append(reply_body)
            thread.reply_authors.append(_REVIEWER_LOGIN)
            done.append(thread)
        return done

    # ------------------------------------------------------------------
    # Adversarial verification (fresh session)
    # ------------------------------------------------------------------

    @staticmethod
    def _format_findings_for_verification(findings: list[ReviewFinding]) -> str:
        """Render *findings* as numbered claims for the verifier prompt.

        Carries only what the finding asserts — site, severity, title,
        description — not the reviewer's summary, fix plan, or suggested code,
        so the verifier judges the claim against the code rather than being
        anchored on the reviewer's argument for it.
        """
        blocks: list[str] = []
        for idx, finding in enumerate(findings):
            blocks.append(
                f"### Finding {idx}\n"
                f"- File: {finding.file}\n"
                f"- Line: {finding.line}\n"
                f"- Severity: {finding.severity}\n"
                f"- Title: {finding.title}\n"
                f"- Description: {finding.description}"
            )
        return "\n\n".join(blocks)

    @staticmethod
    def _parse_verdicts(data: Any) -> dict[int, _Verdict]:
        """Map finding id → :class:`_Verdict` from the verifier's JSON.

        Entries that are not dicts, carry a non-integer id, or name a verdict
        other than ``confirmed``/``refuted``/``revised`` are skipped; the first
        verdict for an id wins.
        """
        if isinstance(data, dict):
            items = data.get("verdicts") or []
        elif isinstance(data, list):
            items = data
        else:
            items = []
        verdicts: dict[int, _Verdict] = {}
        if not isinstance(items, list):
            return verdicts
        for item in items:
            if not isinstance(item, dict):
                continue
            raw_id = item.get("id")
            if isinstance(raw_id, bool):
                continue
            try:
                idx = int(raw_id)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                continue
            verdict = str(item.get("verdict") or "").strip().lower()
            if verdict not in ("confirmed", "refuted", "revised"):
                continue
            revision = item.get("revised")
            verdicts.setdefault(idx, _Verdict(
                verdict=verdict,
                reason=str(item.get("reason") or "").strip(),
                revision=revision if isinstance(revision, dict) else None,
            ))
        return verdicts

    @staticmethod
    def _apply_revision(
        finding: ReviewFinding,
        revision: dict[str, Any] | None,
    ) -> ReviewFinding | None:
        """Return *finding* with the verifier's *revision* applied, or ``None``.

        Omitted, null, or blank fields keep the original value; the same
        normalisation as the review parse applies (``line`` an int ``>= 0``,
        ``severity`` one of ``bug``/``suggestion``/``nit``), and an invalid
        value keeps the original rather than corrupting the finding.

        ``suggested_code`` is never carried over: the verifier never saw the
        original (it is withheld to avoid anchoring), so after a correction it
        may target the wrong line or the wrong fix.  The revision's own
        ``suggested_code`` is used when given; otherwise the revised finding
        posts its ``fix_plan`` instead.

        Returns ``None`` when *revision* is missing or changes nothing, so the
        caller keeps the original as if it were confirmed.
        """
        if not revision:
            return None

        def text(key: str, default: str) -> str:
            value = revision.get(key)
            if isinstance(value, str) and value.strip():
                return value
            return default

        line = finding.line
        raw_line = revision.get("line")
        if raw_line is not None and not isinstance(raw_line, bool):
            try:
                candidate = int(raw_line)
            except (TypeError, ValueError):
                candidate = -1
            if candidate >= 0:
                line = candidate

        severity = text("severity", finding.severity).strip().lower()
        if severity not in ("bug", "suggestion", "nit"):
            severity = finding.severity

        raw_code = revision.get("suggested_code")
        suggested_code = raw_code if isinstance(raw_code, str) and raw_code.strip() else None

        revised = ReviewFinding(
            file=text("file", finding.file).strip(),
            line=line,
            severity=severity,
            title=text("title", finding.title),
            description=text("description", finding.description),
            fix_plan=text("fix_plan", finding.fix_plan),
            suggested_code=suggested_code,
        )
        unchanged = ReviewFinding(
            file=finding.file, line=finding.line, severity=finding.severity,
            title=finding.title, description=finding.description,
            fix_plan=finding.fix_plan, suggested_code=None,
        )
        if revised == unchanged:
            return None
        return revised

    async def _verify(
        self,
        result: ReviewResult,
        info: dict[str, str],
        truncated_diff: str,
    ) -> None:
        """Adversarially verify ``result.findings`` in a fresh agent session.

        A separate :func:`query` call starts a new session, so the verifier
        shares none of the reviewer's context: it sees the PR, the same
        truncated diff, and the findings as bare claims, and tries to disprove
        each one with the same read-only tools.  Per finding it answers:

        * ``confirmed`` — kept as-is.
        * ``refuted`` — moved from ``result.findings`` to ``result.refuted``.
        * ``revised`` — replaced in place by the verifier's corrected finding
          (see :meth:`_apply_revision`) and recorded in ``result.revised``.

        Usage is added to the result's totals.

        Fails open: only an explicit ``refuted`` verdict drops a finding.  A
        failed query, an unusable answer, a missing verdict, or a
        ``revised`` verdict whose revision is missing or changes nothing keeps
        the original finding, so verification can only ever reduce false
        positives or sharpen a finding, never silently lose a real defect.
        An answer unusable twice is also recorded in ``result.unusable``.
        """
        findings = result.findings
        prompt = VERIFY_FINDINGS_PROMPT.format(
            pr_title=info["title"],
            pr_body=info["body"] or "(no description)",
            diff=truncated_diff,
            findings=self._format_findings_for_verification(findings),
        )
        try:
            verdicts = self._parse_verdicts(await self._ask(prompt, "verdicts", result))
        except DisallowedToolError:
            raise
        except Exception as exc:
            logger.warning(
                "Adversarial verification failed; keeping all %d finding(s)",
                len(findings), exc_info=True,
            )
            if isinstance(exc, AnswerError):
                result.unusable.append("verification")
            return

        kept: list[ReviewFinding] = []
        for idx, finding in enumerate(findings):
            verdict = verdicts.get(idx)
            if verdict is None:
                logger.warning(
                    "Verifier returned no verdict for '%s' in %s; keeping it",
                    finding.title, finding.file,
                )
                kept.append(finding)
                continue
            reason = verdict.reason or "(no reason given)"
            if verdict.verdict == "refuted":
                logger.info(
                    "Verifier refuted %s '%s' in %s:%d — %s",
                    finding.severity, finding.title, finding.file,
                    finding.line, reason,
                )
                result.refuted.append(
                    RefutedFinding(finding=finding, reason=verdict.reason),
                )
                continue
            if verdict.verdict == "revised":
                revised = self._apply_revision(finding, verdict.revision)
                if revised is None:
                    logger.warning(
                        "Verifier marked '%s' in %s revised without a usable "
                        "revision; keeping the original",
                        finding.title, finding.file,
                    )
                    kept.append(finding)
                    continue
                logger.info(
                    "Verifier revised %s '%s' in %s:%d → %s '%s' in %s:%d — %s",
                    finding.severity, finding.title, finding.file, finding.line,
                    revised.severity, revised.title, revised.file, revised.line,
                    reason,
                )
                result.revised.append(RevisedFinding(
                    original=finding, revised=revised, reason=verdict.reason,
                ))
                kept.append(revised)
                continue
            kept.append(finding)
        result.findings = kept

    # ------------------------------------------------------------------
    # Review posting
    # ------------------------------------------------------------------

    @staticmethod
    def _format_finding_body(finding: ReviewFinding) -> str:
        """Format a single finding as a GitHub review comment body."""
        icon = {"bug": "\U0001f41b", "suggestion": "\U0001f4a1", "nit": "\u270f\ufe0f"}.get(
            finding.severity, "\U0001f4a1",
        )
        parts = [f"{icon} **{finding.title}**"]
        if finding.description:
            parts.extend(["", finding.description])

        if finding.suggested_code and finding.suggested_code.strip():
            parts.extend(["", "```suggestion", finding.suggested_code, "```"])
        elif finding.fix_plan:
            parts.extend(["", f"**Fix:** {finding.fix_plan}"])

        return "\n".join(parts)

    def _build_review_payload(
        self,
        findings: list[ReviewFinding],
        valid_lines: dict[str, set[int]],
        summary: str,
        filtered: list[ReviewFinding] | None = None,
        unreviewed: Unreviewed | None = None,
    ) -> dict[str, Any]:
        """Build the GitHub PR Review API payload.

        Findings on valid diff lines become inline comments.
        Findings on invalid lines are appended to the review body.
        If *filtered* is non-empty, a note listing issue-tracked findings
        is appended to the review body, and so is one naming the files in
        *unreviewed*.
        """
        comments: list[dict[str, Any]] = []
        overflow: list[str] = []

        for finding in findings:
            file_lines = valid_lines.get(finding.file, set())
            if finding.line > 0 and finding.line in file_lines:
                comments.append({
                    "path": finding.file,
                    "line": finding.line,
                    "body": self._format_finding_body(finding),
                })
            else:
                overflow.append(
                    f"- {_overflow_fingerprint(finding)} "
                    f"**{finding.file}:{finding.line}** [{finding.severity}] "
                    f"— {finding.title}: {finding.description}"
                )

        body_parts = [summary] if summary else []
        if overflow:
            body_parts.append(
                "\n\n"
                + _OVERFLOW_LEGACY_HEADER
                + "\n"
                + _OVERFLOW_SENTINEL_OPEN
                + "\n"
                + "\n".join(overflow)
                + "\n"
                + _OVERFLOW_SENTINEL_CLOSE
                + "\n"
                + _OVERFLOW_ANSWER_HINT,
            )
        if filtered:
            items = "\n".join(
                f"- **{f.file}:{f.line}** — {f.title}"
                for f in filtered
            )
            body_parts.append(
                f"\n\n**Findings already covered by open issues** "
                f"({len(filtered)} skipped):\n{items}",
            )
        if unreviewed and (note := unreviewed_note(unreviewed)):
            body_parts.append(f"\n\n{note}")
        body_parts.append(
            f"\n\n---\n{_INLINE_ANSWER_HINT}\n\n*AI-generated review by "
            "Answerable — new findings fail this check*"
        )

        return {
            "event": "COMMENT",
            "body": "\n".join(body_parts).lstrip("\n"),
            "comments": comments,
        }

    # ------------------------------------------------------------------
    # Disputed finding → issue escalation
    # ------------------------------------------------------------------

    # Phrases ``_thread_disputes_finding`` looks for in the last reply of a
    # review thread.  The active marker is imported from ``answerable.markers``
    # so the two sites cannot drift; the legacy ``bug`` phrasing covers threads
    # closed under the older wording before the marker was renamed.
    _DISAGREEMENT_MARKERS: tuple[str, ...] = (
        _DISAGREEMENT_MARKER,
        "Could not prove this bug",
    )

    @classmethod
    def _is_disagreement(cls, body: str) -> bool:
        """Whether a line of *body* starts with a "Could not prove" verdict, as
        an answer has to (:func:`_read_reply`)."""
        return any(_tool_phrase(line) in cls._DISAGREEMENT_MARKERS for line in _prose_lines(body))

    def _thread_disputes_finding(self, thread: ReviewThread) -> bool:
        """Return ``True`` if the thread's last reply is a "Could not prove" verdict.

        The last by someone who may answer (:meth:`_can_answer`), or by the
        reviewer: the issue opened for it would answer the finding, and anyone
        can comment.  If that can't be read, the thread isn't disputed.
        """
        if not any(map(self._is_disagreement, thread.reply_bodies)):
            return False
        replies = list(zip(thread.reply_bodies, thread.reply_authors, strict=True))
        for body, author in reversed(replies):
            if self._is_reviewer_note(body, author, unread=False):
                return False
            if self._can_answer(author, unread=False):
                return self._is_disagreement(body)
        return False

    def _create_issue_for_disputed_finding(
        self,
        pr_number: int,
        finding: ReviewFinding,
    ) -> int | None:
        """Create a GitHub issue for a finding a thread reply disputed."""
        title = f"{_ISSUE_TITLE_PREFIX} {finding.title}"
        body = (
            f"## Review Finding (PR #{pr_number})\n\n"
            f"- **File:** `{finding.file}`\n"
            f"- **Line:** {finding.line}\n"
            f"- **Severity:** {finding.severity}\n"
            f"- **Description:** {finding.description}\n\n"
        )
        if finding.fix_plan:
            body += f"**Fix plan:** {finding.fix_plan}\n\n"
        if finding.suggested_code:
            body += f"**Suggested code:**\n```\n{finding.suggested_code}\n```\n\n"
        body += (
            "*Escalated by Answerable: a reply on the review thread "
            "disputed this finding, and a later review raised it again.*"
        )
        return self._host.create_issue(
            title, body, labels=[_ISSUE_LABEL, finding.severity],
        )

    def _handle_disagreements(
        self,
        pr_number: int,
        findings: list[ReviewFinding],
        threads: list[ReviewThread] | None = None,
        matches: dict[int, ReviewThread] | None = None,
        judged: set[str] | None = None,
    ) -> tuple[list[ReviewFinding], list[ReviewFinding]]:
        """Escalate findings a thread reply previously disputed.

        Not on the *judged* threads, whose dispute the fix check has settled: if
        posting that failed, the next run retries it, which an issue would stop.

        For each finding whose matching thread ends with a "Could not prove"
        reply (:meth:`_thread_disputes_finding`) and has no existing issue link,
        file an ``ai-review`` issue and reply ``Tracked in #N``.  Returns ``(remaining, escalated)`` —
        escalated findings are removed from the in-flight list so they are
        not re-posted as new inline comments.

        If *threads* is ``None`` the helper fetches them itself; callers that
        already hold a parsed list (e.g. :meth:`post_review`) pass it in to
        avoid a duplicate GraphQL round-trip.
        """
        if not findings:
            return findings, []

        if threads is None:
            raw = self._host.get_pr_review_threads(pr_number)
            if not raw:
                return findings, []
            threads = self._parse_review_threads(raw)
        elif not threads:
            return findings, []

        issues = self._tracking_issues() or []
        escalated: list[ReviewFinding] = []
        remaining: list[ReviewFinding] = []
        if matches is None:
            matches = self._match_findings_to_threads(findings, threads)

        for finding in findings:
            thread = matches.get(id(finding))
            if (
                thread is None
                or thread.is_resolved
                or thread.is_outdated
                or thread.thread_id in (judged or ())
                or not self._thread_disputes_finding(thread)
                or self._thread_has_issue_link(thread)
            ):
                remaining.append(finding)
                continue

            # Reuse an existing matching issue when available.
            matching_issue = self._find_matching_issue(finding, issues)
            issue_num: int | None = None
            if matching_issue is not None:
                num = matching_issue.get("number")
                if num is not None:
                    issue_num = int(num)
                    logger.info(
                        "Linking disputed finding '%s' to existing issue #%d",
                        finding.title, issue_num,
                    )
            if issue_num is None:
                issue_num = self._create_issue_for_disputed_finding(
                    pr_number, finding,
                )
                if issue_num is None:
                    logger.warning(
                        "Failed to create issue for disputed finding '%s' — "
                        "leaving in-flight",
                        finding.title,
                    )
                    remaining.append(finding)
                    continue
                logger.info(
                    "Created issue #%d for disputed finding '%s'",
                    issue_num, finding.title,
                )

            reply_body = f"Tracked in #{issue_num} \u2014 {_ESCALATION_NOTE}"
            try:
                self._host.reply_to_review_comment(
                    pr_number, thread.comment_id, reply_body,
                )
            except Exception:
                # The issue was already created/reused above, so the finding is
                # now tracked and must be removed from the in-flight list. A
                # transient reply failure here (network blip, GraphQL 5xx) must
                # not propagate out of post_review and drop the remaining
                # findings. Skip the in-memory mirror: the thread
                # was not actually annotated on GitHub, so the next run may file
                # a duplicate, which is preferable to aborting the whole pass.
                logger.warning(
                    "Failed to annotate thread for disputed finding '%s' with "
                    "Tracked in #%d — issue created but thread not linked; a "
                    "duplicate may be filed on the next run",
                    finding.title, issue_num, exc_info=True,
                )
                escalated.append(finding)
                continue
            # Mirror the just-posted reply into the in-memory thread state, so
            # later steps see the issue link (#stale-issue-link guard).
            thread.reply_bodies.append(reply_body)
            thread.reply_authors.append(_REVIEWER_LOGIN)
            escalated.append(finding)

        return remaining, escalated

    # ------------------------------------------------------------------
    # Review posting
    # ------------------------------------------------------------------

    def post_review(
        self,
        pr_number: int,
        findings: list[ReviewFinding],
        summary: str,
        diff: str | None = None,
        persisting: list[PersistingFinding] | None = None,
        fixed: list[FixedThread] | None = None,
        unreviewed: Unreviewed | None = None,
        rejected: list[FixedThread] | None = None,
    ) -> PostReviewResult:
        """Post an inline review on the PR.

        If *diff* is provided it is used to validate line numbers;
        otherwise all findings are posted as-is.

        *persisting* (from :attr:`ReviewResult.persisting`) are bugs the dedupe
        session matched to resolved threads.  Each is re-checked against the
        freshly fetched threads — skipped if its thread is gone, no longer
        resolved, or now issue-linked, filtered if an open issue tracks it —
        and otherwise its thread gets a "defect persists" reply and is
        unresolved, exactly like a ``reopen`` from
        :meth:`_categorize_by_thread_state`.  One reply per thread.  A bug
        whose thread can't be reopened is posted as a new comment.

        *fixed* (from :attr:`ReviewResult.fixed`) are open threads the fix
        check found fixed or rightly disputed; each still eligible is resolved
        with a reply saying why (:meth:`_resolve_fixed_threads`).  *rejected*
        (from :attr:`ReviewResult.rejected`) are those whose dispute the code
        contradicts; each gets a reply (:meth:`_reject_disputes`).

        *unreviewed* (from :attr:`ReviewResult.unreviewed`) is named in the
        review body if a review is posted; it never causes one.

        Returns a :class:`PostReviewResult` describing what was posted,
        flagged as persisting on a resolved thread, filtered (tracked by
        issues), skipped (existing threads), and resolved as fixed.
        """
        if not findings and not persisting and not fixed and not rejected:
            # Nothing to post, so a failed thread read must not fail the run.
            logger.info("No findings to post")
            return PostReviewResult(posted=[], reopened=[], filtered=[], skipped=[])

        valid_lines: dict[str, set[int]] = (
            self._parse_diff_lines(diff) if diff else {}
        )

        # When no diff was provided at all (None), treat all lines as valid.
        # But if a diff WAS provided (even empty string) and parsed to empty
        # (e.g., binary diff), leave valid_lines empty so findings go to overflow.
        if diff is None and not valid_lines:
            for f in [*findings, *(p.finding for p in persisting or [])]:
                valid_lines.setdefault(f.file, set()).add(f.line)

        # Fetch and parse PR review threads once — both the disagreement
        # handler and the thread-state categorizer consume them.
        raw_threads = self._host.get_pr_review_threads(pr_number)
        threads = self._parse_review_threads(raw_threads) if raw_threads else []
        # Made once, from every finding, before the steps below take some out.
        matches = self._match_findings_to_threads(findings, threads)

        # Resolve threads whose defect is gone, unless a finding of this run
        # matches one.  Done first so no early return below skips it.
        resolved, unresolvable = self._resolve_fixed_threads(
            pr_number, fixed or [], threads, findings,
        )
        contradicted = self._reject_disputes(pr_number, rejected or [], threads)

        # Escalate findings a thread reply previously disputed BEFORE filtering
        # by issue tracking.  If a finding's matching thread already has a
        # "Could not prove" reply *and* a separate ai-review issue exists, the
        # filter would otherwise drop it silently and leave the disputed
        # thread permanently in its "Could not prove" state.  Running
        # escalation first lets the reviewer post `Tracked in #N` on the
        # thread (reusing the existing issue) before the filter removes it.
        findings, disputed = self._handle_disagreements(
            pr_number, findings, threads=threads, matches=matches,
            judged={e.thread.thread_id for e in [*(fixed or []), *(rejected or [])] if e.disputed},
        )

        # Filter out remaining findings already tracked by open GitHub issues.
        post_disagreement = findings
        findings = self._filter_tracked_findings(findings)
        filtered = [f for f in post_disagreement if f not in findings]

        persist_reopen, persist_new, persist_skip, persist_filtered = self._recheck_persisting(
            persisting or [], threads,
        )
        filtered.extend(persist_filtered)

        if not findings and not persist_reopen and not persist_new:
            logger.info(
                "No findings left to post — %d filtered, %d escalated",
                len(filtered), len(disputed),
            )
            return PostReviewResult(
                posted=[], reopened=[], filtered=filtered, skipped=persist_skip,
                disputed=disputed, resolved=resolved,
                unresolvable=unresolvable, rejected=contradicted,
            )

        # Categorize remaining findings by review thread state
        if findings:
            new_findings, skip, reopen = self._categorize_by_thread_state(
                pr_number, findings, threads=threads, matches=matches,
            )
        else:
            new_findings, skip, reopen = [], [], []
        new_findings = [*new_findings, *persist_new]
        skip.extend(persist_skip)

        # Reply on, and unresolve, resolved threads where the defect persists —
        # once per thread, whichever path matched it.
        reopened_findings: list[ReviewFinding] = []
        reopened_threads: set[str] = set()
        for finding, thread in [*reopen, *persist_reopen]:
            if thread.thread_id in reopened_threads:
                skip.append(finding)
                continue
            reopened_threads.add(thread.thread_id)
            if self._reopen_thread(pr_number, finding, thread):
                reopened_findings.append(finding)
            else:
                new_findings.append(finding)

        if not new_findings:
            logger.info("No new findings to post")
            return PostReviewResult(
                posted=[], reopened=reopened_findings,
                filtered=filtered, skipped=skip,
                disputed=disputed, resolved=resolved,
                unresolvable=unresolvable, rejected=contradicted,
            )

        payload = self._build_review_payload(
            new_findings, valid_lines, summary, filtered=filtered,
            unreviewed=unreviewed,
        )

        try:
            self._host.post_pr_review(pr_number, payload)
        except GitHubError as exc:
            logger.warning("Failed to post review: %s", exc)
            raise

        return PostReviewResult(
            posted=new_findings, reopened=reopened_findings,
            filtered=filtered, skipped=skip,
            disputed=disputed, resolved=resolved,
            unresolvable=unresolvable, rejected=contradicted,
        )

    def _recheck_persisting(
        self,
        persisting: list[PersistingFinding],
        threads: list[ReviewThread],
    ) -> tuple[
        list[tuple[ReviewFinding, ReviewThread]],
        list[ReviewFinding],
        list[ReviewFinding],
        list[ReviewFinding],
    ]:
        """Split *persisting* into ``(reopen, new, skip, filtered)`` against fresh state.

        The dedupe session saw the threads as they were during the review; by
        posting time a thread may have been unresolved, linked to an issue, or
        deleted.  Each entry is looked up again by thread ID in *threads* and
        re-checked with :meth:`_should_reopen`; an entry whose finding an open
        issue now tracks is filtered.  One whose thread is gone, or is open but
        can't hold the finding back (:meth:`_holds_back`), is posted as new.
        """
        if not persisting:
            return [], [], [], []
        by_id = {t.thread_id: t for t in threads}
        issues = self._tracking_issues() or []
        reopen: list[tuple[ReviewFinding, ReviewThread]] = []
        new: list[ReviewFinding] = []
        skip: list[ReviewFinding] = []
        filtered: list[ReviewFinding] = []
        for entry in persisting:
            finding = entry.finding
            thread = by_id.get(entry.thread.thread_id)
            if thread is not None and not self._holds_back(finding, thread):
                thread = None
            if thread is not None and not self._should_reopen(finding, thread):
                logger.info(
                    "Not reopening thread for '%s' in %s — it is open, answered "
                    "or issue-linked now",
                    finding.title, finding.file,
                )
                skip.append(finding)
            elif self._is_finding_tracked(finding, issues):
                logger.info(
                    "Not reopening thread for '%s' in %s — tracked by open issue",
                    finding.title, finding.file,
                )
                filtered.append(finding)
            elif thread is None:
                new.append(finding)
            else:
                reopen.append((finding, thread))
        return reopen, new, skip, filtered

    # ------------------------------------------------------------------
    # Reply-coverage audit (read-only, makes no model call)
    # ------------------------------------------------------------------

    def _can_answer(self, login: str, *, unread: bool | None = None) -> bool:
        """Return ``True`` if *login* may answer a finding.

        A person needs write access to the repository, as GitHub reports it: the
        author association on a comment doesn't say.  A bot (``name[bot]``) has
        to be in *trusted_bots*.  Each person is looked up once per run; a
        failed lookup raises :class:`~answerable.github.GitHubError`, so the
        gate fails closed.  A review doesn't fail for it: it passes as *unread*
        what to assume then, whichever leaves the finding in sight.
        """
        if login.endswith("[bot]"):
            return login.removesuffix("[bot]").lower() in self._trusted_bots
        if not login:
            return False
        if unread is not None and login in self._unreadable:
            return unread
        if login not in self._permissions:
            try:
                self._permissions[login] = self._host.get_permission(login)
            except GitHubError as exc:
                if unread is None:
                    raise
                self._unreadable.add(login)
                logger.warning("%s", exc)
                return unread
        return self._permissions[login] in _WRITE_PERMISSIONS

    def _resolver_counts(self, thread: ReviewThread, *, unread: bool | None = None) -> bool:
        """Whether resolved *thread* was resolved by someone whose resolving it counts.

        That is someone who may answer (:meth:`_can_answer`, where *unread* is
        explained), or the reviewer itself.  The reviewer doesn't know its own
        login, so it is told by the bot that wrote the finding or, on a thread
        someone else started, the first "defect persists" reply: a later one may
        be a copy.  GitHub types the
        resolver as a User even when it is a bot, but keeps the suffix
        ("github-actions[bot]").
        """
        if thread.resolved_by == _REVIEWER_LOGIN:  # in this run
            return True
        if thread.resolved_by.endswith("[bot]") and thread.resolved_by == self._reviewer_login(thread):
            return True
        return self._can_answer(thread.resolved_by, unread=unread)

    @staticmethod
    def _reviewer_login(thread: ReviewThread) -> str:
        """The reviewer's login as *thread* tells it (:meth:`_resolver_counts`), or ``""``."""
        if _AI_FINDING_RE.match(thread.body or ""):
            return thread.author
        return next((
            author for body, author in zip(
                [thread.body or "", *thread.reply_bodies],
                [thread.author, *thread.reply_authors], strict=True,
            ) if body.startswith(_DEFECT_PERSISTS_MARKER) and author.endswith("[bot]")
        ), "")

    def _is_audited(self, thread: ReviewThread) -> bool:
        """Whether *thread* is the reviewer's to audit.

        Its root is a finding (:data:`_AI_FINDING_RE`), or the reviewer has
        reopened it (:meth:`_is_reviewer_note`).  The note may be the first
        comment left, if whoever started the thread deleted theirs.
        """
        return _AI_FINDING_RE.match(thread.body or "") is not None or any(
            self._is_reviewer_note(body, author) for body, author in zip(
                [thread.body or "", *thread.reply_bodies],
                [thread.author, *thread.reply_authors], strict=True,
            )
        )

    def _unanswered_reason(self, thread: ReviewThread) -> str | None:
        """Say why *thread*, if it is the reviewer's to audit
        (:meth:`_is_audited`), is unanswered.

        ``None`` means it is answered, or not the reviewer's.  Being outdated
        doesn't answer a thread.

        Resolving it does, by the reviewer or someone who may answer
        (:meth:`_resolver_counts`).  Otherwise the newest reply that says something
        decides: an answer (:func:`_read_reply`), "reopened", or one of the
        reviewer's own replies (:data:`_REVIEWER_NOTE_MARKERS`), after which the thread needs an answer again.  Anything else is skipped, so a
        "thanks" doesn't undo an answer.  A reply by someone who may not answer
        is skipped too, whatever it says.
        """
        if not self._is_audited(thread):
            return None
        why = ""
        if thread.is_resolved:
            if self._resolver_counts(thread):
                return None
            if thread.resolved_by.endswith("[bot]"):
                why = f"@{thread.resolved_by} resolved it; bots count only if listed in trusted-bots."
            elif thread.resolved_by:
                why = f"@{thread.resolved_by} resolved it but doesn't have write access to this repository."
            else:
                why = "It is resolved, but GitHub doesn't say by whom."

        vague = ""  # what to say if no reply came close to an answer
        replies = list(zip(thread.reply_bodies, thread.reply_authors, strict=True))
        for body, author in reversed(replies):
            who = f"@{author or 'ghost'}"  # GitHub's name for a deleted account
            if self._is_reviewer_note(body, author):
                if body.startswith(_DISPUTE_REJECTED_MARKER):
                    return why or vague or (
                        "The reviewer checked the dispute and the code contradicts it; its reply says "
                        "how. Resolve the thread to overrule it, or answer again."
                    )
                return why or vague or (
                    "The reviewer found it again, or resolved it and someone "
                    "unresolved it, after the last answer."
                )
            if body.startswith(_REVIEWER_NOTE_MARKERS):
                continue  # a copy of one
            said = _read_reply(body)
            if said in (REPLY_ANSWERS, REPLY_REOPENS):
                if self._can_answer(author):
                    return None if said == REPLY_ANSWERS else why or vague or f"{who} reopened it."
                if said == REPLY_ANSWERS and not why:
                    why = (
                        f"{who} stated an answer; bots count only if listed in trusted-bots."
                        if author.endswith("[bot]") else
                        f"{who} stated an answer but doesn't have write access to this repository."
                    )
            elif said == REPLY_NO_ANSWER:
                vague = vague or f"The latest reply, by {who}, has no line that starts with an answer."
            elif not why:
                why = {
                    REPLY_UNFINISHED: (
                        f"{who}'s reply says it is fixed, but a question mark or a word after that "
                        "(such as not, once, will or reverted) makes it read as unfinished. If the "
                        "fix has landed, move the explanation to a line of its own."
                    ),
                    REPLY_NO_COMMIT: (
                        f"{who}'s reply starts like a fix but names no commit, pull request or "
                        "URL. Push the fix first, then name its commit."
                    ),
                    REPLY_NO_REASON: (
                        f"{who} disputed it without a colon and a reason of at least two words, "
                        "or in a question."
                    ),
                    REPLY_NO_ISSUE: f"{who} said it is tracked but named no issue.",
                }[said]
        return why or vague or "No one has replied."

    def _union_overflow_findings(self, pr_number: int) -> list[OverflowFinding]:
        """Return the union of overflow findings across *every* review body.

        The reviewer emits a non-cumulative, per-commit block, so a finding that
        appeared only in a superseded middle review is still open — reading only
        the newest block silently dropped it from selection.  Walks
        every body carrying a block oldest-first, the newest occurrence winning
        on title/description so the displayed text tracks the latest review.
        Returns ``[]`` when no review carries a block.

        Deduping is *cross-body only*: since the handle is now the coarse
        ``severity|file|line`` key, two genuinely-different findings the
        reviewer emitted at one out-of-diff site share a fingerprint, so
        collapsing by fingerprint alone would silently drop one of them.  Within
        a single block, repeated occurrences of a handle are therefore distinct
        findings and all are kept; across blocks the same handle is the same
        logical finding re-rendered.  The block carrying the most occurrences of
        a handle wins (the newest on a tie), which keeps every same-site finding
        while a title re-wording across reviews still collapses to one.

        The dedupe key is the *canonical* one from :func:`_overflow_merge_key`,
        not the raw embedded handle, so a block carrying a legacy title-derived
        handle — re-minted each review — collapses onto the current coarse
        handle rather than surviving once per legacy review.
        """
        merged: dict[str, list[OverflowFinding]] = {}
        for body in self._host.get_pr_review_bodies(pr_number):
            if _extract_overflow_block(body) is None:
                continue
            per_body: dict[str, list[OverflowFinding]] = {}
            for finding in _parse_overflow_findings(body):
                per_body.setdefault(
                    _overflow_merge_key(finding), [],
                ).append(finding)
            for key, occurrences in per_body.items():
                if len(occurrences) >= len(merged.get(key, ())):
                    merged[key] = occurrences
        # Sorted by site rather than left in oldest-block-first insertion order,
        # so the audit's output is stable across runs regardless of how many
        # reviews happened to carry the block.
        return sorted(
            (f for occurrences in merged.values() for f in occurrences),
            key=lambda f: (f.file, f.line, f.fingerprint, f.title),
        )

    def find_unreplied_comments(self, pr_number: int) -> UnrepliedComments:
        """Audit which of the reviewer's own findings still lack an answer.

        Read-only: inspects the PR's current comment state and reports every
        finding the reviewer is responsible for — inline thread or overflow —
        that is still open and unanswered.  Makes no model call and posts
        nothing.

        * **Inline** — AI review threads with an :meth:`_unanswered_reason`.
        * **Overflow** — the union of findings across every review body carrying
          an overflow block (:meth:`_union_overflow_findings`) that no
          acknowledgement by someone who may answer (:meth:`_can_answer`)
          covers (:func:`_parse_overflow_ack`, :func:`_drop_acked`).

        :meth:`CodeHost.check_connectivity` is probed first, and it and every
        read raise :class:`~answerable.github.GitHubError` on failure, so the
        gate fails closed rather than pass falsely.
        """
        self._host.check_connectivity(pr_number)
        raw_threads = self._host.get_pr_review_threads(pr_number)
        threads = self._parse_review_threads(raw_threads) if raw_threads else []
        report = UnrepliedComments()
        for thread in threads:
            reason = self._unanswered_reason(thread)
            if reason is not None:
                report.inline.append(thread)
                report.inline_notes[thread.thread_id] = reason

        findings = self._union_overflow_findings(pr_number)
        if not findings:
            return report
        counted: list[str] = []
        uncounted: list[str] = []
        for comment in self._host.get_pr_comments(pr_number):
            body = str(comment.get("body") or "")
            # A comment without the marker answers nothing, whoever wrote it.
            if _OVERFLOW_ACK_SENTINEL in body and not self._can_answer(
                _author_login(comment.get("author")),
            ):
                uncounted.append(body)
            else:
                counted.append(body)
        report.overflow = _drop_acked(findings, _parse_overflow_ack(counted))
        report.overflow_notes = self._overflow_ack_notes(
            pr_number, report.overflow, counted, uncounted,
        )
        return report

    def _overflow_ack_notes(
        self,
        pr_number: int,
        unanswered: list[OverflowFinding],
        comment_bodies: list[str],
        uncounted_bodies: list[str],
    ) -> dict[str, str]:
        """Say why acknowledgements written for *unanswered* findings did not count.

        *uncounted_bodies* are roll-ups by people who may not answer; a valid
        acknowledgement in one is named first (:data:`ACK_NO_WRITE`).  Six
        mistakes are worth naming too, because the roll-up gives no feedback
        of its own: its plain fix is followed by a word that makes it read as
        unfinished (:data:`ACK_FIX_HELD_BACK`); the handle sits only on a line
        copied from the review, which reads as the finding itself
        (:data:`ACK_PASTED_FINDING`); on a roll-up
        line that has no verdict (:data:`ACK_WITHOUT_VERDICT`); it follows another handle on a verdict
        line, where only the first is counted (:data:`ACK_NOT_FIRST`); or the
        roll-up was submitted as a review rather than as a PR comment
        (:data:`ACK_IN_REVIEW`) — a review re-runs the gate, so it is a natural
        place to answer, but only comments are read; or a verdict line was
        posted in a comment without the roll-up marker
        (:data:`ACK_WITHOUT_MARKER`), the likeliest slip of all.  The first
        reason that applies wins.  The reviewer's own review
        bodies, the ones carrying an overflow block, are never taken for an
        acknowledgement.  Reads only, and only when something is unanswered.
        """
        if not unanswered:
            return {}
        no_write = _parse_overflow_ack(uncounted_bodies)
        pasted = _parse_overflow_ack_pasted(comment_bodies)
        held_back = _parse_overflow_ack_held_back(comment_bodies)
        without_verdict = _parse_overflow_ack_listed(comment_bodies)
        not_first = _parse_overflow_ack_trailing(comment_bodies)
        without_marker = _parse_overflow_ack_unmarked(comment_bodies)
        in_review = _parse_overflow_ack_listed([
            body for body in self._host.get_pr_review_bodies(pr_number)
            if _extract_overflow_block(body) is None
        ])
        notes: dict[str, str] = {}
        for finding in unanswered:
            handles = _acking_handles(finding)
            if handles & no_write:
                notes[finding.fingerprint] = ACK_NO_WRITE
            elif handles & held_back:
                notes[finding.fingerprint] = ACK_FIX_HELD_BACK
            elif handles & pasted:
                # Pasted as context, with the answer written where it isn't
                # read: that answer's place is the thing to say.
                if handles & in_review:
                    notes[finding.fingerprint] = ACK_IN_REVIEW
                elif handles & without_marker:
                    notes[finding.fingerprint] = ACK_WITHOUT_MARKER
                else:
                    notes[finding.fingerprint] = ACK_PASTED_FINDING
            elif handles & without_verdict:
                notes[finding.fingerprint] = ACK_WITHOUT_VERDICT
            elif handles & not_first:
                notes[finding.fingerprint] = ACK_NOT_FIRST
            elif handles & in_review:
                notes[finding.fingerprint] = ACK_IN_REVIEW
            elif handles & without_marker:
                notes[finding.fingerprint] = ACK_WITHOUT_MARKER
        return notes
