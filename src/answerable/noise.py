"""The facts a finding carries beyond its place and text, and which findings are posted.

A finding may say what it is about (``category``, one of
:data:`~answerable.settings.CATEGORIES`), whether its defect was already in
the code before the pull request (``pre_existing``), what makes a bug happen
(``trigger``), and which team rule it applies (``rule``).  The verifier adds
how sure it is that the defect is real (``confidence``).  Each is a model's
claim, so each is checked or bounded here before it changes anything:

- :class:`DiffFacts` says whether Python can confirm a finding is in code the
  pull request does not change.  ``pre_existing`` is forced off for a finding
  on a line the diff adds, in a file the diff creates, renames, copies or
  deletes, with no line, or in a changed file whose lines the run could not
  read.
- :class:`NoisePolicy` holds the trusted settings that keep findings from
  being posted: ``min_severity``, ``min_confidence``, ``ignore_categories``
  and ``pre_existing = "omit"`` (:meth:`NoisePolicy.split`), and
  ``max_findings`` (:meth:`NoisePolicy.cap`).  ``min_confidence`` and
  ``ignore_categories`` never hold back a bug, and neither does the cap.
  A finding is judged by the severity the gate judges it by
  (:func:`~answerable.policy.gate_severity`), so a bug the verifier revised
  down is still a bug here.  A finding without a confidence (verification
  off, or no verdict) is kept.

Everything here is pure: the review, the dry run and posting share it.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, TypeVar

from answerable.gitattributes import unquote_c
from answerable.policy import gate_severity
from answerable.settings import CATEGORIES, CONFIDENCES, PRE_EXISTING_POLICIES, SEVERITIES

if TYPE_CHECKING:
    from answerable.settings import Settings

T = TypeVar("T")

# Why the noise filters held a finding back, in the order they are checked.
SUPPRESS_REASONS: tuple[str, ...] = (
    "min-severity", "min-confidence", "ignore-categories", "pre-existing",
)
# Why a finding was left out past ``max_findings``.
CAPPED_REASON = "max-findings"

# How each reason reads in the job summary and the dry-run output.
REASON_TEXT: dict[str, str] = {
    "min-severity": "below min-severity",
    "min-confidence": "below min-confidence",
    "ignore-categories": "in ignore-categories",
    "pre-existing": "pre-existing (omitted)",
    CAPPED_REASON: "past max-findings",
}

_CATEGORY_ALIASES = {"error handling": "error-handling", "errors": "error-handling"}
_HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_GIT_PATH_RE = re.compile(r" b/(.+)$")
# Header lines that make a file new to the pull request.
_FRESH_HEADERS = ("new file mode", "rename from", "rename to", "copy from", "copy to")


def normalize_category(value: object) -> str:
    """*value* as one of :data:`CATEGORIES`; anything else is ``"other"``."""
    if not isinstance(value, str):
        return "other"
    text = value.strip().lower().replace("_", "-")
    text = _CATEGORY_ALIASES.get(text, text)
    return text if text in CATEGORIES else "other"


def normalize_confidence(value: object) -> str | None:
    """*value* as one of :data:`CONFIDENCES`, or ``None`` when it is none of them."""
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    return text if text in CONFIDENCES else None


def severity_rank(severity: object) -> int:
    """0 for ``nit``, 1 for ``suggestion``, 2 for ``bug``; an unknown severity ranks as a suggestion."""
    return SEVERITIES.index(severity) if severity in SEVERITIES else 1


def confidence_rank(confidence: object) -> int:
    """1 to 3 from ``low`` to ``high``; 0 when unknown."""
    return CONFIDENCES.index(confidence) + 1 if confidence in CONFIDENCES else 0


def _severity(finding: object) -> object:
    """The severity the filters and the cap judge *finding* by: the gate's
    (:func:`~answerable.policy.gate_severity`, the higher of its severity and
    the one the review first reported), else its own."""
    severity = gate_severity(finding)
    return severity if severity is not None else getattr(finding, "severity", None)


def _is_bug(finding: object) -> bool:
    return _severity(finding) == "bug"


def _is_pre_existing(finding: object) -> bool:
    return getattr(finding, "pre_existing", False) is True


@dataclass(frozen=True)
class NoisePolicy:
    """The trusted settings that decide which findings are posted, and how.

    Build one with :meth:`from_settings`; ``NoisePolicy()`` is the built-in
    defaults, which hold nothing back.
    """

    min_severity: str = "nit"
    min_confidence: str = "low"
    ignore_categories: frozenset[str] = frozenset()
    pre_existing: str = "block"
    max_findings: int = 0
    agent_prompt: bool = False

    @classmethod
    def from_settings(cls, settings: Settings) -> NoisePolicy:
        pre_existing = settings.get_str("pre_existing")
        return cls(
            min_severity=settings.get_str("min_severity"),
            min_confidence=settings.get_str("min_confidence"),
            ignore_categories=frozenset(c.lower() for c in settings.get_list("ignore_categories")),
            pre_existing=pre_existing if pre_existing in PRE_EXISTING_POLICIES else "block",
            max_findings=max(0, settings.get_int("max_findings")),
            agent_prompt=settings.get_bool("agent_prompt"),
        )

    # -- Filters ----------------------------------------------------------------

    def reason(self, finding: object) -> str | None:
        """Why *finding* is not posted (one of :data:`SUPPRESS_REASONS`), or ``None``."""
        severity = _severity(finding)
        if severity_rank(severity) < severity_rank(self.min_severity):
            return "min-severity"
        if not _is_bug(finding):
            confidence = getattr(finding, "confidence", None)
            known = confidence_rank(confidence)
            if known and known < confidence_rank(self.min_confidence):
                return "min-confidence"
            if normalize_category(getattr(finding, "category", None)) in self.ignore_categories:
                return "ignore-categories"
        if self.pre_existing == "omit" and _is_pre_existing(finding):
            return "pre-existing"
        return None

    def split(self, findings: Iterable[T]) -> tuple[list[T], list[tuple[T, str]]]:
        """``(kept, held back)``: *findings* the filters pass, in order, and the
        rest with the reason for each."""
        kept: list[T] = []
        held: list[tuple[T, str]] = []
        for finding in findings:
            why = self.reason(finding)
            if why is None:
                kept.append(finding)
            else:
                held.append((finding, why))
        return kept, held

    # -- The cap ------------------------------------------------------------------

    def cap(self, findings: Sequence[T]) -> tuple[list[T], list[T]]:
        """``(posted, capped)``: at most ``max_findings`` of *findings*, in order.

        Every bug is posted, and counts toward the limit.  The other slots go
        to the highest severity, then the highest confidence, then by file
        and line.  ``max_findings = 0`` posts them all.
        """
        if self.max_findings <= 0 or len(findings) <= self.max_findings:
            return list(findings), []
        ranked = sorted(range(len(findings)), key=lambda i: _cap_key(findings[i]))
        keep = set(ranked[: self.max_findings])
        keep.update(i for i, finding in enumerate(findings) if _is_bug(finding))
        posted = [f for i, f in enumerate(findings) if i in keep]
        capped = [f for i, f in enumerate(findings) if i not in keep]
        return posted, capped

    # -- The gate -----------------------------------------------------------------

    def non_blocking(self, finding: object) -> bool:
        """Whether posting *finding* does not fail the review (``pre_existing = "non-blocking"``)."""
        return self.pre_existing == "non-blocking" and _is_pre_existing(finding)

    def blocking(self, findings: Iterable[T]) -> list[T]:
        """The *findings* whose posting fails the review."""
        return [f for f in findings if not self.non_blocking(f)]


def _cap_key(finding: object) -> tuple[int, int, str, int]:
    line = getattr(finding, "line", 0)
    return (
        -severity_rank(_severity(finding)),
        -confidence_rank(getattr(finding, "confidence", None)),
        str(getattr(finding, "file", "")),
        line if isinstance(line, int) and not isinstance(line, bool) else 0,
    )


@dataclass(frozen=True)
class DiffFacts:
    """What the reviewed diff shows of each file, for checking ``pre_existing``.

    ``added`` maps a file (its ``+++ b/`` path) to the new-file line numbers
    of its added lines; ``fresh`` holds the files the diff creates, renames,
    copies or deletes; ``paths`` every file it names.  ``unknown`` holds changed
    files whose lines the run could not read, and ``unlisted`` says GitHub
    did not list every changed file, so any file the diff does not name may
    be one.  ``unsure`` says the same of a diff that names a file git quoted
    (a name with bytes outside ASCII, a quote, a backslash or a control
    character), which a finding may spell another way, or one whose name
    could not be read.
    """

    added: dict[str, frozenset[int]] = field(default_factory=dict)
    fresh: frozenset[str] = frozenset()
    paths: frozenset[str] = frozenset()
    unknown: frozenset[str] = frozenset()
    unlisted: bool = False
    unsure: bool = False

    @classmethod
    def of(cls, diff: object, coverage: Any = None) -> DiffFacts:
        """The facts of *diff* and, when given, what *coverage*
        (:class:`~answerable.scope.Coverage`) says the run could not read."""
        added: dict[str, set[int]] = {}
        fresh: set[str] = set()
        paths: set[str] = set()
        unsure = False
        for block in _file_blocks(diff if isinstance(diff, str) else ""):
            path, is_fresh, lines = _read_block(block)
            if block and block[0].startswith("diff --git ") and (path is None or '"' in block[0]):
                unsure = True
            if path is None:
                continue
            paths.add(path)
            added.setdefault(path, set()).update(lines)
            if is_fresh:
                fresh.add(path)
        omitted = getattr(coverage, "omitted", None)
        unknown = {
            path for path, _ in (omitted if isinstance(omitted, list) else [])
            if isinstance(path, str) and path not in paths
        }
        unlisted = getattr(coverage, "unlisted", 0)
        return cls(
            added={path: frozenset(lines) for path, lines in added.items()},
            fresh=frozenset(fresh),
            paths=frozenset(paths),
            unknown=frozenset(unknown),
            unlisted=isinstance(unlisted, int) and not isinstance(unlisted, bool) and unlisted > 0,
            unsure=unsure,
        )

    def confirms_pre_existing(self, file: object, line: object) -> bool:
        """Whether a finding at *file*:*line* is surely not on code the pull request adds."""
        if not isinstance(file, str) or not isinstance(line, int) or isinstance(line, bool):
            return False
        if line <= 0 or file in self.fresh or line in self.added.get(file, frozenset()):
            return False
        return file in self.paths or not (file in self.unknown or self.unlisted or self.unsure)


def _file_blocks(diff: str) -> list[list[str]]:
    blocks: list[list[str]] = []
    for line in diff.split("\n"):
        if line.startswith("diff --git ") or not blocks:
            blocks.append([])
        blocks[-1].append(line)
    return blocks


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


def _git_line_path(line: str) -> str | None:
    """The ``b/`` path of a ``diff --git`` line, quoted or not."""
    if line.endswith('"'):
        start = line.rfind(' "b/')
        name = git_name(line[start + 1:]) if start != -1 else ""
        return (name[2:] or None) if name.startswith("b/") else None
    match = _GIT_PATH_RE.search(line)
    return match.group(1) if match else None


def _read_block(lines: list[str]) -> tuple[str | None, bool, set[int]]:
    """One file's ``(path, fresh, added line numbers)``.

    The path is the ``+++ b/`` one, else the ``diff --git`` line's ``b/``
    path for a file with no hunks.  A deleted file has its ``--- a/`` path
    and counts as fresh: none of its lines are in the new code.  Names git
    quoted are decoded (:func:`git_name`).
    """
    path: str | None = None
    old_path: str | None = None
    deleted = False
    fresh = False
    added: set[int] = set()
    number = 0
    in_hunk = False
    for line in lines:
        header = _HUNK_HEADER_RE.match(line)
        if header:
            number = int(header.group(1))
            in_hunk = True
            continue
        if in_hunk:
            if line.startswith("+"):
                added.add(number)
                number += 1
                continue
            if line.startswith(" ") or not line:
                number += 1
                continue
            if line.startswith(("-", "\\")):
                continue
            in_hunk = False
        if line.startswith("+++ "):
            target = git_name(line[4:])
            if target.startswith("b/"):
                path = target[2:]
            elif target.strip() == "/dev/null":
                deleted = True
        elif line.startswith(_FRESH_HEADERS) or line.strip() == "--- /dev/null":
            fresh = True
        elif line.startswith("--- "):
            source = git_name(line[4:])
            if source.startswith("a/"):
                old_path = source[2:]
    if deleted:
        return old_path or None, True, set()
    if path is None and lines and lines[0].startswith("diff --git "):
        path = _git_line_path(lines[0])
    return path or None, fresh, added
