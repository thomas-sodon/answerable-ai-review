"""Split a PR diff into review shards instead of truncating it.

Pure functions over diff text, no I/O.  :func:`plan_shards` packs the
per-file chunks of a diff, in their original order, into at most
``max_shards`` shards that each respect the same ``max_diff_chars`` /
``max_files`` budgets a single truncated review uses, so a large PR is
reviewed in parts rather than losing its biggest files.

Counting rule for the omission note: a file is *omitted* only when none of
its text made it into any shard.  A file split at hunk boundaries whose
later pieces did not fit is *truncated*, not omitted: it is not counted, and
the last shard, which ends with that file's last included piece, carries a
``[truncated]`` marker right after it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# File patterns to skip when truncating or sharding large diffs.
_SKIP_PATTERNS = re.compile(
    r"(^package-lock\.json$|^yarn\.lock$|^Pipfile\.lock$|^poetry\.lock$"
    r"|\.min\.js$|\.min\.css$|\.generated\.|\.lock$)",
)

_FILE_BOUNDARY_RE = re.compile(r"(?=^diff --git )", re.MULTILINE)
_HUNK_BOUNDARY_RE = re.compile(r"(?=^@@ )", re.MULTILINE)
_CHUNK_PATH_RE = re.compile(r" b/(.+)$")

_TRUNCATED_MARKER = "\n[truncated]\n"

# Most file names listed in a shard header before the list is clipped.
_HEADER_FILE_CAP = 20


def split_file_chunks(diff: str) -> list[str]:
    """Split *diff* on ``diff --git`` boundaries, dropping blank chunks."""
    return [p for p in _FILE_BOUNDARY_RE.split(diff) if p.strip()]


def chunk_path(chunk: str) -> str | None:
    """Return the ``b/`` path from a chunk's ``diff --git`` line, if any."""
    match = _CHUNK_PATH_RE.search(chunk.split("\n", 1)[0])
    return match.group(1) if match else None


def is_noise_chunk(chunk: str) -> bool:
    """Return ``True`` if *chunk* is a lockfile or generated/minified file."""
    path = chunk_path(chunk)
    return bool(path and _SKIP_PATTERNS.search(path))


def omitted_note(count: int) -> str:
    """The note appended to a diff when *count* files were left out."""
    return f"\n[{count} file(s) omitted due to size limits]\n"


@dataclass(frozen=True)
class ShardPlan:
    """A diff packed into review shards.

    ``shards[i]`` is the diff text of shard ``i`` (the last one carrying the
    omission note when ``omitted`` > 0); ``files[i]`` is the set of paths it
    covers.  ``omitted`` counts files none of whose text is in any shard.
    """

    shards: tuple[str, ...]
    files: tuple[frozenset[str], ...]
    omitted: int


def _hard_cut(text: str, budget: int) -> str:
    return text[:budget] + _TRUNCATED_MARKER


def _split_file(chunk: str, budget: int) -> list[str]:
    """Split one file chunk into pieces of at most *budget* characters.

    A chunk within budget is returned whole.  Otherwise it is split at
    ``@@`` hunk boundaries, greedily grouping consecutive hunks, and each
    piece repeats the file header (everything before the first hunk) so the
    piece still parses as a diff of that file.  A header plus a single hunk
    that alone exceeds the budget, or a chunk with no hunks, is hard-cut
    with a ``[truncated]`` marker, as a truncated single-file review is.

    A chunk that does not start with ``diff --git`` (a diff without git
    headers, which may hold several files' ``---``/``+++`` headers) is
    hard-cut too: repeating its first header on later hunks would attribute
    another file's lines to the first file.
    """
    if len(chunk) <= budget:
        return [chunk]
    if not chunk.startswith("diff --git "):
        return [_hard_cut(chunk, budget)]
    parts = _HUNK_BOUNDARY_RE.split(chunk)
    header, hunks = parts[0], parts[1:]
    if not hunks:
        return [_hard_cut(chunk, budget)]
    pieces: list[str] = []
    current = ""
    for hunk in hunks:
        if current and len(current) + len(hunk) <= budget:
            current += hunk
            continue
        if current:
            pieces.append(current)
        current = header + hunk
        if len(current) > budget:
            pieces.append(_hard_cut(current, budget))
            current = ""
    if current:
        pieces.append(current)
    return pieces


def plan_shards(
    diff: str, *, max_diff_chars: int, max_files: int, max_shards: int,
) -> ShardPlan:
    """Pack *diff* into at most *max_shards* shards.

    Noise files (:data:`_SKIP_PATTERNS`) are skipped.  The remaining file
    chunks are split by :func:`_split_file` and packed next-fit, in original
    diff order, each shard holding at most *max_diff_chars* characters and
    *max_files* distinct files.  Packing stops at the first piece that does
    not fit once *max_shards* shards are open; every file with no piece in
    any shard is counted in ``omitted`` and noted on the last shard.  When
    packing stops partway through a file, the last shard (which ends with
    that file's last included piece) also gets a ``[truncated]`` marker.

    A non-positive *max_diff_chars*, *max_files* or *max_shards* yields no
    shards, with every non-blank chunk counted as omitted.
    """
    chunks = split_file_chunks(diff)
    if max_diff_chars <= 0 or max_files <= 0 or max_shards <= 0:
        return ShardPlan(shards=(), files=(), omitted=len(chunks))

    kept = [c for c in chunks if not is_noise_chunk(c)]
    shards: list[list[str]] = []
    shard_files: list[set[str]] = []
    shard_chunks: list[set[int]] = []
    included: set[int] = set()
    done = False
    cut_short = False
    for idx, chunk in enumerate(kept):
        path = chunk_path(chunk) or ""
        for piece in _split_file(chunk, max_diff_chars):
            fits = bool(shards) and (
                sum(len(p) for p in shards[-1]) + len(piece) <= max_diff_chars
                and (idx in shard_chunks[-1] or len(shard_chunks[-1]) < max_files)
            )
            if not fits:
                if len(shards) >= max_shards:
                    done = True
                    cut_short = idx in included
                    break
                shards.append([])
                shard_files.append(set())
                shard_chunks.append(set())
            shards[-1].append(piece)
            shard_chunks[-1].add(idx)
            if path:
                shard_files[-1].add(path)
            included.add(idx)
        if done:
            break

    omitted = len(kept) - len(included)
    texts = ["".join(parts) for parts in shards]
    if cut_short and not texts[-1].endswith(_TRUNCATED_MARKER):
        texts[-1] += _TRUNCATED_MARKER
    if omitted and texts:
        texts[-1] += omitted_note(omitted)
    return ShardPlan(
        shards=tuple(texts),
        files=tuple(frozenset(f) for f in shard_files),
        omitted=omitted,
    )


def shard_header(plan: ShardPlan, index: int) -> str:
    """A short plain header telling the reviewer shard *index* is one part.

    Lists, in shard order, the files covered by the *other* shards (a file
    split across shards appears there too), capped at
    :data:`_HEADER_FILE_CAP` names.
    """
    others: list[str] = []
    for i, files in enumerate(plan.files):
        if i != index:
            others.extend(f for f in sorted(files) if f not in others)
    shown = ", ".join(others[:_HEADER_FILE_CAP]) or "(none)"
    if len(others) > _HEADER_FILE_CAP:
        shown += f", … (+{len(others) - _HEADER_FILE_CAP} more)"
    return (
        f"[Diff part {index + 1} of {len(plan.shards)}. Other parts of this PR "
        f"are reviewed separately; files in other parts: {shown}]\n"
    )
