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
``[truncated]`` marker right after it.  :class:`Unreviewed` names both kinds.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from answerable.gitattributes import unquote_c
from answerable.sanitize import has_hidden

# File patterns to skip when truncating or sharding large diffs.
_SKIP_PATTERNS = re.compile(
    r"(^package-lock\.json$|^yarn\.lock$|^Pipfile\.lock$|^poetry\.lock$"
    r"|\.min\.js$|\.min\.css$|\.generated\.|\.lock$)",
)

# Lockfiles left out as noise, by exact file name: the package managers' own
# lock files, whose changes the review can't judge line by line.
NOISE_LOCKFILES: frozenset[str] = frozenset({
    "package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml", "bun.lock",
    "bun.lockb", "deno.lock", "poetry.lock", "Pipfile.lock", "pdm.lock", "uv.lock", "Cargo.lock",
    "Gemfile.lock", "composer.lock", "go.sum", "flake.lock", "Podfile.lock", "packages.lock.json",
    "mix.lock", "pubspec.lock",
})
# File names that generated code has; such a file is noise only with a header.
GENERATED_NAME_RE = re.compile(
    r"\.generated\.|\.pb\.go$|_pb2(?:_grpc)?\.pyi?$|\.pb\.(?:cc|h|swift|dart)$"
    r"|_(?:grpc_)?pb\.(?:js|d\.ts)$|\.g\.dart$|\.freezed\.dart$|\.designer\.cs$"
    r"|\.g\.cs$|_generated\.go$|\.gen\.go$|^zz_generated\.",
)
# The header a code generator writes: "generated ... do not edit", either order.
_GENERATED_HEADER_RE = re.compile(
    r"\bgenerated\b.*\bdo not (?:edit|modify)\b|\bdo not (?:edit|modify)\b.*\bgenerated\b",
    re.IGNORECASE,
)
# Lines at the top of a file that a generated header is looked for in.
_HEADER_LINES = 10
_MINIFIED_NAME_RE = re.compile(r"\.min\.(?:js|css)$|\.map$")
# Average characters per added line above which a minified name is noise.
MINIFIED_LINE_CHARS = 300

_FILE_BOUNDARY_RE = re.compile(r"(?=^diff --git )", re.MULTILINE)
_HUNK_BOUNDARY_RE = re.compile(r"(?=^@@ )", re.MULTILINE)
_HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_GIT_LINE = "diff --git "
_CHUNK_PATH_RE = re.compile(r" b/(.+)$")

_TRUNCATED_MARKER = "\n[truncated]\n"

# Most file names listed in a shard header before the list is clipped.
_HEADER_FILE_CAP = 20

# Most file names per list in :func:`unreviewed_note`, and most characters of one.
_NOTE_FILE_CAP = 20
_NAME_CHARS = 200

# Characters :func:`display_name` replaces, besides every hidden character
# (:func:`~answerable.sanitize.has_hidden`).  The PR's author picks file names,
# and one is shown on a single line, inside a code span, in a review body that
# :func:`~answerable.review._parse_overflow_findings` reads back: so no control
# or text-direction characters, no backtick, and none of ``<``, ``>`` and ``*``,
# which the overflow sentinels and the legacy overflow header are made of.  The
# bracket of ``##[`` goes too: the Actions runner reads ``##[command]`` as a
# workflow command anywhere in a log line, not only at its start.
_UNSAFE_NAME_RE = re.compile(
    r"[\x00-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069<>*`]|(?<=##)\[",
)


def split_file_chunks(diff: str) -> list[str]:
    """Split *diff* on ``diff --git`` boundaries, dropping blank chunks."""
    return [p for p in _FILE_BOUNDARY_RE.split(diff) if p.strip()]


def git_name(text: str) -> str:
    """A file name as git writes it in a diff header: C-quoted names
    (``"b/caf\\303\\251.py"``) decoded, others as they are; ``""`` for a
    quoted name that is not closed where *text* ends.

    The tab git ends a ``---`` or ``+++`` line with, when the name it gives
    holds a space, is not part of the name: git quotes a name with a tab.
    """
    text = text.removesuffix("\t")
    if not text.startswith('"'):
        return text
    unquoted = unquote_c(text)
    if unquoted is None or unquoted[1]:
        return ""
    return unquoted[0]


def _git_line_names(line: str) -> tuple[str | None, str | None]:
    """The old and new names of a ``diff --git a/<old> b/<new>`` line, when
    they can be told apart.

    Quoted names are decoded.  Two unquoted names are read only when they
    are the same (the line splits into equal halves): a name may hold
    ``" b/"``, so where the second one starts is otherwise unknown.
    """
    rest = line[len(_GIT_LINE):]
    if '"' in rest:
        # git quotes a name with a quote, so an unquoted one holds none.
        if rest.startswith('"'):
            first = unquote_c(rest)
            if first is None:
                return None, None
            old, tail = first
        else:
            cut = rest.find(' "')
            if cut == -1:
                return None, None
            old, tail = rest[:cut], rest[cut:]
        new = git_name(tail[1:]) if tail.startswith(" ") else ""
    else:
        half = (len(rest) - 1) // 2
        old, new = rest[:half], rest[half + 1:]
        if len(rest) % 2 == 0 or rest[half] != " " or old[2:] != new[2:]:
            return None, None
    old_name = old[2:] if old.startswith("a/") else ""
    new_name = new[2:] if new.startswith("b/") else ""
    return old_name or None, new_name or None


def file_paths(chunk: str) -> tuple[str | None, str | None]:
    """``(new, old)``: the path of the file *chunk* changes after the change
    and before it, read from the chunk's header lines.

    *new* is ``None`` for a deleted file and *old* for a new one; both are
    ``None`` when the chunk does not start with ``diff --git`` or no name in
    it can be read.  Each comes from the ``+++ b/`` or ``--- a/`` line, else
    the ``rename``/``copy`` line, else the ``diff --git`` line
    (:func:`_git_line_names`), so a file with no hunks (an empty, binary or
    mode-only change) has its paths too.  Names are read as git writes them
    (:func:`git_name`), never from the text after the first ``" b/"``: a
    name may hold that.
    """
    lines = chunk.split("\n@@", 1)[0].split("\n")
    if not lines[0].startswith(_GIT_LINE):
        return None, None
    found: dict[str, str] = {}
    gone: set[str] = set()
    for line in lines[1:]:
        if line.startswith(("+++ ", "--- ")):
            side = "new" if line[0] == "+" else "old"
            name = git_name(line[4:])
            if name == "/dev/null":
                gone.add(side)
            elif name[:2] == ("b/" if side == "new" else "a/") and name[2:]:
                found.setdefault(side, name[2:])
        elif line.startswith(("rename to ", "copy to ")):
            found.setdefault("moved-new", git_name(line.split(" ", 2)[2]))
        elif line.startswith(("rename from ", "copy from ")):
            found.setdefault("moved-old", git_name(line.split(" ", 2)[2]))
        elif line.startswith("new file mode"):
            gone.add("old")
        elif line.startswith("deleted file mode"):
            gone.add("new")
    old_name, new_name = _git_line_names(lines[0])
    new = None if "new" in gone else found.get("new") or found.get("moved-new") or new_name
    old = None if "old" in gone else found.get("old") or found.get("moved-old") or old_name
    return new or None, old or None


def chunk_path(chunk: str) -> str | None:
    """Return the ``b/`` path from a chunk's ``diff --git`` line, if any."""
    match = _CHUNK_PATH_RE.search(chunk.split("\n", 1)[0])
    return match.group(1) if match else None


def chunk_paths(chunk: str) -> tuple[str, ...]:
    """Every path *chunk* names (:func:`file_paths`): its new path, then its
    old one when that differs; ``()`` when it names none."""
    new, old = file_paths(chunk)
    return tuple(dict.fromkeys(path for path in (new, old) if path))


def _hunk_lines(chunk: str) -> list[tuple[str, int]]:
    """The added (``+``) and context lines of *chunk*'s hunks, with their new line numbers.

    Lines end only at ``\n``, as in git's diffs: a form feed or line
    separator inside an added line can't start a hunk.
    """
    lines: list[tuple[str, int]] = []
    number = 0
    in_hunk = False
    for line in chunk.split("\n"):
        header = _HUNK_HEADER_RE.match(line)
        if header:
            number = int(header.group(1))
            in_hunk = True
            continue
        if not in_hunk or line.startswith("-") or line.startswith("\\"):
            continue
        if line.startswith(("+", " ")) or not line:
            lines.append((line, number))
            number += 1
        else:
            in_hunk = False
    return lines


def _added_lines(chunk: str) -> list[tuple[str, int]]:
    return [(line[1:], number) for line, number in _hunk_lines(chunk) if line.startswith("+")]


def has_generated_header(chunk: str) -> bool:
    """Whether *chunk* adds a "generated ... do not edit" line in the file's first lines."""
    return any(
        number <= _HEADER_LINES and _GENERATED_HEADER_RE.search(text)
        for text, number in _added_lines(chunk)
    )


def is_minified(chunk: str) -> bool:
    """Whether *chunk*'s added lines average more than :data:`MINIFIED_LINE_CHARS` characters."""
    added = _added_lines(chunk)
    if not added:
        return False
    return sum(len(text) for text, _ in added) / len(added) > MINIFIED_LINE_CHARS


def noise_reason(chunk: str) -> str | None:
    """Why *chunk* is noise (``lockfile``, ``generated`` or ``minified``), or ``None``.

    Decided from the file's paths and what the diff adds to it: a lockfile
    by its exact name (:data:`NOISE_LOCKFILES`), at any depth; a generated
    file by its name (:data:`GENERATED_NAME_RE`) and a "generated ... do not
    edit" header in its first lines; a minified file (``*.min.js``,
    ``*.min.css`` or ``*.map``) by added lines that average more than
    :data:`MINIFIED_LINE_CHARS` characters.  Every path must have the name: a
    file renamed from ``auth.py`` to ``yarn.lock`` is reviewed.  A chunk
    without a ``diff --git`` path is never noise.  :func:`is_noise_chunk`,
    which :func:`truncate_diff` and :func:`plan_shards` use, does not ask it:
    it goes by the name alone (:data:`_SKIP_PATTERNS`).
    """
    paths = chunk_paths(chunk)
    if not paths:
        return None
    names = [path.rsplit("/", 1)[-1] for path in paths]
    if all(name in NOISE_LOCKFILES for name in names):
        return "lockfile"
    if all(GENERATED_NAME_RE.search(name) for name in names) and has_generated_header(chunk):
        return "generated"
    if all(_MINIFIED_NAME_RE.search(name) for name in names) and is_minified(chunk):
        return "minified"
    return None


def is_noise_chunk(chunk: str) -> bool:
    """Return ``True`` if *chunk* is a lockfile or generated/minified file."""
    path = chunk_path(chunk)
    return bool(path and _SKIP_PATTERNS.search(path))


def file_name(chunk: str) -> str:
    """Name a chunk's file for people: :func:`chunk_path`, else its header.

    Git quotes a path holding non-ASCII or special characters, and
    :func:`chunk_path` doesn't read those, so the ``diff --git`` line stands in.
    """
    first_line = chunk.split("\n", 1)[0]
    if not first_line.startswith("diff --git "):
        return "(unnamed file)"
    return chunk_path(chunk) or first_line.removeprefix("diff --git ").strip() or "(unnamed file)"


def display_name(name: str) -> str:
    """Return *name* safe to show in a log line, an annotation or a code span.

    Every hidden character (:func:`~answerable.sanitize.has_hidden`) becomes
    ``?`` too, so a body that names the file passes
    :func:`~answerable.sanitize.is_postable`.
    """
    shown = _UNSAFE_NAME_RE.sub("?", name)
    return "".join("?" if has_hidden(ch) else ch for ch in shown)[:_NAME_CHARS]


@dataclass(frozen=True)
class Unreviewed:
    """Names of the files the size limits kept from a full review.

    ``omitted`` files were left out entirely; ``cut`` files were reviewed only
    in part.  Noise files, which are skipped on purpose, are in neither.
    """

    omitted: tuple[str, ...] = ()
    cut: tuple[str, ...] = ()


def unreviewed_note(unreviewed: Unreviewed, cap: int | None = _NOTE_FILE_CAP) -> str:
    """One line naming the files in *unreviewed*, or ``""`` if there are none.

    Each list is clipped to *cap* names (``None`` for no limit).
    """
    lists: list[str] = []
    for label, names in (("Left out", unreviewed.omitted), ("Cut short", unreviewed.cut)):
        if not names:
            continue
        shown = ", ".join(f"`{display_name(n)}`" for n in names[:cap])
        if cap is not None and len(names) > cap:
            shown += f" and {len(names) - cap} more"
        lists.append(f"{label}: {shown}.")
    if not lists:
        return ""
    return (
        "Not fully reviewed: the pull request is over the size limits. "
        + " ".join(lists)
        + " Raise max-diff-chars, max-files or max-shards to cover them."
    )


def omitted_note(count: int) -> str:
    """The note appended to a diff when *count* files were left out."""
    return f"\n[{count} file(s) omitted due to size limits]\n"


@dataclass(frozen=True)
class ShardPlan:
    """A diff packed into review shards.

    ``shards[i]`` is the diff text of shard ``i`` (the last one carrying the
    omission note when ``omitted`` > 0); ``files[i]`` is the set of paths it
    covers.  ``omitted`` counts files none of whose text is in any shard.
    ``omitted_files`` names them, noise files aside, and ``cut_files`` names the
    files only part of whose text is.
    """

    shards: tuple[str, ...]
    files: tuple[frozenset[str], ...]
    omitted: int
    # The paths of the omitted files, and of files cut short, in diff order.
    omitted_paths: tuple[str, ...] = field(default=(), compare=False)
    truncated_paths: tuple[str, ...] = field(default=(), compare=False)
    omitted_files: tuple[str, ...] = ()
    cut_files: tuple[str, ...] = ()


def _path_of(chunk: str) -> str:
    return chunk_path(chunk) or ""


@dataclass(frozen=True)
class Truncation:
    """A diff cut down to one review's budget, and what was left out of it.

    ``omitted`` holds ``(path, reason)`` for each file none of whose text is
    in ``text``: ``max-files`` past the file limit, ``size`` past the
    character budget.  ``truncated`` holds the paths of files cut short.
    ``omitted_chunks`` and ``cut_chunks`` are the same files as indices into
    :func:`split_file_chunks` of the diff, in diff order, so a caller can
    name them (:func:`file_name`).  Noise files dropped as noise are in
    neither.
    """

    text: str
    omitted: tuple[tuple[str, str], ...] = ()
    truncated: tuple[str, ...] = ()
    omitted_chunks: tuple[int, ...] = ()
    cut_chunks: tuple[int, ...] = ()


def truncate_diff(
    diff: str, *, max_diff_chars: int, max_files: int, skip_noise: bool = True,
) -> Truncation:
    """Cut *diff* to at most *max_files* files and about *max_diff_chars* characters.

    Noise files (:data:`_SKIP_PATTERNS`) are dropped first unless
    *skip_noise* is false.  Files past *max_files* are dropped, then the largest file,
    one at a time, until the rest fit; a single file still over budget is
    hard-cut with ``[truncated]``.  The text ends with the
    :func:`omitted_note` when any file was dropped.  A non-positive
    *max_diff_chars* keeps nothing but that note, counting every chunk.
    """
    if not diff:
        return Truncation(diff)
    chunks = split_file_chunks(diff)
    if max_diff_chars <= 0:
        return Truncation(
            omitted_note(len(chunks)), tuple((_path_of(c), "size") for c in chunks),
            omitted_chunks=tuple(range(len(chunks))),
        )
    kept = [i for i, c in enumerate(chunks) if not (skip_noise and is_noise_chunk(c))]
    omitted: list[tuple[str, str]] = []
    dropped: list[int] = []
    if len(kept) > max_files:
        past = kept[max(max_files, 0):]
        omitted += [(_path_of(chunks[i]), "max-files") for i in past]
        dropped += past
        kept = kept[: max(max_files, 0)]
    while sum(len(chunks[i]) for i in kept) > max_diff_chars and len(kept) > 1:
        largest = max(range(len(kept)), key=lambda n: len(chunks[kept[n]]))
        index = kept.pop(largest)
        omitted.append((_path_of(chunks[index]), "size"))
        dropped.append(index)
    texts = [chunks[i] for i in kept]
    truncated: tuple[str, ...] = ()
    cut: tuple[int, ...] = ()
    if len(kept) == 1 and len(texts[0]) > max_diff_chars:
        truncated = (_path_of(texts[0]),)
        cut = (kept[0],)
        texts[0] = texts[0][:max_diff_chars] + _TRUNCATED_MARKER
    text = "".join(texts)
    if omitted:
        text += omitted_note(len(omitted))
    return Truncation(
        text, tuple(omitted), truncated, omitted_chunks=tuple(sorted(dropped)), cut_chunks=cut,
    )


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
    skip_noise: bool = True,
) -> ShardPlan:
    """Pack *diff* into at most *max_shards* shards.

    Noise files (:data:`_SKIP_PATTERNS`) are skipped unless *skip_noise* is
    false.  The remaining file
    chunks are split by :func:`_split_file` and packed next-fit, in original
    diff order, each shard holding at most *max_diff_chars* characters and
    *max_files* distinct files.  Packing stops at the first piece that does
    not fit once *max_shards* shards are open; every file with no piece in
    any shard is counted in ``omitted`` and noted on the last shard.  When
    packing stops partway through a file, the last shard (which ends with
    that file's last included piece) also gets a ``[truncated]`` marker.

    A non-positive *max_diff_chars*, *max_files* or *max_shards* yields no
    shards, with every non-blank chunk counted as omitted (and every one that
    is not noise named).
    """
    chunks = split_file_chunks(diff)
    if max_diff_chars <= 0 or max_files <= 0 or max_shards <= 0:
        return ShardPlan(
            shards=(), files=(), omitted=len(chunks),
            omitted_paths=tuple(_path_of(c) for c in chunks),
            omitted_files=tuple(file_name(c) for c in chunks if not is_noise_chunk(c)),
        )

    kept = [c for c in chunks if not (skip_noise and is_noise_chunk(c))]
    shards: list[list[str]] = []
    shard_files: list[set[str]] = []
    shard_chunks: list[set[int]] = []
    included: set[int] = set()
    hard_cut: set[int] = set()
    cut: set[int] = set()
    done = False
    cut_short = False
    for idx, chunk in enumerate(kept):
        path = chunk_path(chunk) or ""
        for piece in _split_file(chunk, max_diff_chars):
            if piece.endswith(_TRUNCATED_MARKER):
                hard_cut.add(idx)
            fits = bool(shards) and (
                sum(len(p) for p in shards[-1]) + len(piece) <= max_diff_chars
                and (idx in shard_chunks[-1] or len(shard_chunks[-1]) < max_files)
            )
            if not fits:
                if len(shards) >= max_shards:
                    done = True
                    cut_short = idx in included
                    if cut_short:
                        cut.add(idx)
                    break
                shards.append([])
                shard_files.append(set())
                shard_chunks.append(set())
            shards[-1].append(piece)
            shard_chunks[-1].add(idx)
            if path:
                shard_files[-1].add(path)
            included.add(idx)
            if piece != chunk and piece.endswith(_TRUNCATED_MARKER):
                cut.add(idx)
        if done:
            if cut_short:
                hard_cut.add(idx)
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
        omitted_paths=tuple(_path_of(c) for i, c in enumerate(kept) if i not in included),
        truncated_paths=tuple(_path_of(kept[i]) for i in sorted(hard_cut & included)),
        omitted_files=tuple(file_name(c) for i, c in enumerate(kept) if i not in included),
        cut_files=tuple(file_name(kept[i]) for i in sorted(cut)),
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
