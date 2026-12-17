"""Which files of a pull request's diff are reviewed, and what the review covered.

:class:`DiffScope` decides, file by file, whether a diff chunk is reviewed.
In order: ``include_paths`` (when set, a file none of whose paths match is
left out), ``exclude_paths`` (a file all of whose paths match is left out),
``gitattributes_filter = "generated"`` (a file the default branch's root
``.gitattributes`` marks ``linguist-generated``), then the noise rules
(:func:`answerable.shard.noise_reason`).  A file's paths are its new path and,
for a rename or copy, its old one.  The settings come only from trusted
layers (flags, the environment, the default branch's settings file).

:class:`Coverage` records what the review did not read: files *excluded* by
those rules, files *omitted* for size or because GitHub gave no text for
them, and files *truncated*.  Exclusions are chosen by the repository, so
they leave the review complete; omissions and truncations do not.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from answerable.gitattributes import GitAttributes
from answerable.paths import PathMatcher
from answerable.settings import Settings
from answerable.shard import ShardPlan, Truncation, chunk_paths, noise_reason, split_file_chunks

# Why a file was left out by the repository's own rules.
EXCLUDE_REASONS: tuple[str, ...] = (
    "lockfile", "generated", "minified", "include-paths", "exclude-paths", "gitattributes",
)
# Why a file could not be reviewed: the run's limits, GitHub, or (``--local``) git.
OMIT_REASONS: tuple[str, ...] = (
    "size", "max-files", "no-patch", "file-name", "api-limit", "no-diff", "filter",
)

# How each reason reads in a review body, the job summary and the log.
REASON_TEXT: dict[str, str] = {
    "lockfile": "lockfiles",
    "generated": "generated files",
    "minified": "minified files",
    "include-paths": "outside include-paths",
    "exclude-paths": "in exclude-paths",
    "gitattributes": "linguist-generated in .gitattributes",
    "size": "over the size limits",
    "max-files": "over max-files",
    "no-patch": "no diff from GitHub",
    "file-name": "unusable file names",
    "api-limit": "past the files GitHub lists",
    "no-diff": "no diff from git",
    "filter": "under a filter the repository's git configuration sets",
}

# File names listed in a review body's coverage lines.
_NAMES_SHOWN = 10
_NAME_CHARS = 200


@dataclass
class Coverage:
    """What a review read of the diff.

    ``files`` counts the changed files known.  ``excluded`` and ``omitted``
    hold ``(path, reason)``; ``unlisted`` counts files past the end of the
    list GitHub gives (paths unknown); ``truncated`` holds files reviewed in
    part.
    """

    files: int = 0
    excluded: list[tuple[str, str]] = field(default_factory=list)
    omitted: list[tuple[str, str]] = field(default_factory=list)
    unlisted: int = 0
    truncated: list[str] = field(default_factory=list)

    @property
    def not_reviewed(self) -> int:
        """Files none of whose text was reviewed."""
        return len(self.excluded) + len(self.omitted) + self.unlisted

    @property
    def complete(self) -> bool:
        """Whether nothing was left out or cut short for size, or for lack of text."""
        return not self.omitted and not self.unlisted and not self.truncated

    def count(self, reason: str) -> int:
        return sum(1 for _, why in [*self.excluded, *self.omitted] if why == reason) + (
            self.unlisted if reason == "api-limit" else 0
        )

    def by_reason(self) -> dict[str, int]:
        """Files not reviewed, counted by reason, in :data:`REASON_TEXT` order."""
        counts = Counter(why for _, why in [*self.excluded, *self.omitted])
        if self.unlisted:
            counts["api-limit"] += self.unlisted
        return {reason: counts[reason] for reason in REASON_TEXT if counts[reason]}

    def add_truncation(self, truncation: Truncation) -> None:
        self.omitted.extend(truncation.omitted)
        self.truncated.extend(truncation.truncated)

    def add_plan(self, plan: ShardPlan) -> None:
        self.omitted.extend((path, "size") for path in plan.omitted_paths)
        self.truncated.extend(plan.truncated_paths)

    def merge(self, other: Coverage) -> None:
        """Add the files *other* counted (what GitHub's file list left out)."""
        self.files += other.files
        self.excluded.extend(other.excluded)
        self.omitted.extend(other.omitted)
        self.unlisted += other.unlisted
        self.truncated.extend(other.truncated)


@dataclass(frozen=True)
class DiffScope:
    """The repository's rules for which files are reviewed (see the module docstring)."""

    include: PathMatcher = field(default_factory=PathMatcher)
    exclude: PathMatcher = field(default_factory=PathMatcher)
    generated: GitAttributes | None = None

    @classmethod
    def from_settings(
        cls, settings: Settings, gitattributes: GitAttributes | None = None,
    ) -> DiffScope:
        """The scope *settings* give; *gitattributes* applies only with
        ``gitattributes_filter = "generated"``."""
        use_attributes = settings.get_str("gitattributes_filter") == "generated"
        return cls(
            include=PathMatcher.of(settings.get_list("include_paths")),
            exclude=PathMatcher.of(settings.get_list("exclude_paths")),
            generated=gitattributes if use_attributes else None,
        )

    def exclusion(self, chunk: str) -> str | None:
        """Why *chunk* is left out (one of :data:`EXCLUDE_REASONS`), or ``None``."""
        paths = chunk_paths(chunk)
        if not paths:
            return None
        if self.include.patterns and not any(self.include.matches(p) for p in paths):
            return "include-paths"
        if self.exclude.patterns and all(self.exclude.matches(p) for p in paths):
            return "exclude-paths"
        if self.generated is not None and all(self.generated.is_set(p) for p in paths):
            return "gitattributes"
        return noise_reason(chunk)

    def apply(self, diff: str) -> tuple[str, Coverage]:
        """The part of *diff* to review, and a :class:`Coverage` of what was left out."""
        kept: list[str] = []
        coverage = Coverage()
        for chunk in split_file_chunks(diff):
            coverage.files += 1
            reason = self.exclusion(chunk)
            if reason is None:
                kept.append(chunk)
            else:
                coverage.excluded.append((chunk_paths(chunk)[0], reason))
        return "".join(kept), coverage


def _counts(items: Iterable[tuple[str, int]]) -> str:
    return ", ".join(f"{REASON_TEXT.get(reason, reason)}: {n}" for reason, n in items)


def coverage_note(coverage: Coverage, shown: Callable[[str], str]) -> str:
    """The review body's lines on files it did not read, or ``""`` when there are none.

    Python-built; each path goes through *shown*, which must make it inert
    Markdown (such as :func:`answerable.sanitize.markdown_path`).  Starts with
    a blank line.
    """
    lines: list[str] = []
    if coverage.not_reviewed:
        names = [path for path, _ in [*coverage.excluded, *coverage.omitted]]
        lines.append(
            f"**Not reviewed:** {_files(coverage.not_reviewed)} "
            f"({_counts(coverage.by_reason().items())})" + _listing(names, shown) + ".",
        )
    if coverage.truncated:
        lines.append(
            f"**Reviewed in part:** {_files(len(coverage.truncated))} cut short at the size limits"
            + _listing(coverage.truncated, shown) + ".",
        )
    return "\n\n" + "\n".join(lines) if lines else ""


def _files(n: int) -> str:
    return f"{n} file" if n == 1 else f"{n} files"


def _listing(paths: list[str], shown: Callable[[str], str]) -> str:
    named = [p for p in paths if p]
    if not named:
        return ""
    clipped = [p if len(p) <= _NAME_CHARS else p[:_NAME_CHARS] + "…" for p in named[:_NAMES_SHOWN]]
    text = ": " + ", ".join(shown(p) for p in clipped)
    if len(named) > _NAMES_SHOWN:
        text += f" and {len(named) - _NAMES_SHOWN} more"
    return text
