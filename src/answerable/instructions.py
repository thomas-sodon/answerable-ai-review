"""Trusted instructions and context for the review and verification sessions.

Everything here comes from the repository's maintainers, never from the pull
request: the settings (flags, the environment, the settings file) and files
read through the API from the default branch, at the commit the settings
file came from (:func:`fetch_context_files`).

:class:`ReviewContext` holds it all and renders the trusted section
(:meth:`ReviewContext.section`) that :mod:`answerable.prompt` places before
any pull-request data:

- ``review_instructions`` and the instructions file (``REVIEW.md``) add focus
  and rules;
- ``path_instructions`` add rules for the files matching their globs, and
  appear only when a file the prompt shows matches;
- ``exclusions`` and the learnings file say what not to report.  They are
  the only trusted relaxers: the verifier may refute a finding citing one by
  id, and Python checks the id exists and covers the finding's file
  (:meth:`ReviewContext.relaxer`);
- the agent guidelines (``AGENTS.md`` and the like) are background only.

The context directories (``dirs``) are checked by :mod:`answerable.contextdirs`
before they get here.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Literal, Protocol

from answerable.github import BranchHead, FileContentError
from answerable.local import LocalFileContentError
from answerable.paths import PathMatcher
from answerable.rules import split_given_id
from answerable.sanitize import strip_hidden
from answerable.settings import FILE_OFF, Settings

logger = logging.getLogger("answerable")

# The largest instructions or learnings file read.  A bigger one ends the run
# when a setting names it, and is left out with a warning when it has the
# default name (:func:`fetch_context_files`).
MAX_INSTRUCTIONS_BYTES = 20 * 1024
# The largest agent guideline file read; a bigger one is skipped with a warning.
MAX_GUIDELINE_BYTES = 64 * 1024
# Characters of each agent guideline file shown to the sessions.
MAX_GUIDELINE_CHARS = 20_000
# Tried when ``instructions_file`` is left at its default and that file is absent.
FALLBACK_INSTRUCTIONS_FILE = ".github/answerable/REVIEW.md"
# The files ``agent_guidelines = "default-branch"`` reads, in this order.
GUIDELINE_FILES = ("AGENTS.md", "CLAUDE.md", ".github/copilot-instructions.md")
# Most learnings read from the file; the rest are left out with a warning.
MAX_LEARNINGS = 200

RuleKind = Literal["exclusion", "learning"]

# A file the host read that is not usable text (too large, not a file, not
# UTF-8); ``reason`` says which.  Any other error is a failed read.
_CONTENT_ERRORS = (FileContentError, LocalFileContentError)


class FileHost(Protocol):
    """The two reads a default-branch file needs (as :class:`~answerable.config.ConfigHost`)."""

    def get_default_branch_sha(self) -> BranchHead: ...

    def get_file_text(self, path: str, sha: str, *, max_bytes: int = ...) -> str | None: ...


class TrustedFileError(RuntimeError):
    """A required file on the default branch could not be read; ``path`` names it."""

    def __init__(self, path: str, cause: BaseException) -> None:
        super().__init__(f"could not read {path} from the default branch: {cause}")
        self.path = path
        self.cause = cause


@dataclass(frozen=True)
class TrustedFile:
    """A file read from the default branch, and its text."""

    path: str
    text: str


@dataclass(frozen=True)
class Rule:
    """An exclusion or a learning: something the review need not report.

    ``paths`` limits it to the files matching one of these globs (empty: any file).
    """

    id: str
    text: str
    kind: RuleKind
    paths: tuple[str, ...] = ()

    def covers(self, path: object) -> bool:
        """Whether the rule applies to a finding in *path*."""
        if not self.paths:
            return True
        return isinstance(path, str) and PathMatcher.of(self.paths).matches(path)


@dataclass(frozen=True)
class PathInstruction:
    """Instructions for the files matching one of ``paths``."""

    id: str
    paths: tuple[str, ...]
    text: str

    def applies(self, paths: Iterable[str]) -> bool:
        matcher = PathMatcher.of(self.paths)
        return any(matcher.matches(path) for path in paths)


@dataclass
class ContextFiles:
    """What :func:`fetch_context_files` read.

    ``asked`` lists every path it tried, for the notice that a pull request's
    edits to them apply after merge.  ``skipped`` lists ``"path (reason)"``
    for agent guideline files it could not use, and ``unused`` the same for
    instructions and learnings files with the default names that are not
    usable text.
    """

    instructions: TrustedFile | None = None
    learnings: TrustedFile | None = None
    guidelines: list[TrustedFile] = field(default_factory=list)
    asked: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    unused: list[str] = field(default_factory=list)


def _file_setting(settings: Settings, name: str, *, default_branch: bool) -> str | None:
    """The path *name* asks for, or ``None`` when it is off or not wanted.

    A file is read when the settings come from the default branch, or when
    the setting was given explicitly.
    """
    path = settings.get_str(name)
    if path == FILE_OFF or not path:
        return None
    if not default_branch and settings.source(name) == "default":
        return None
    return path


def files_wanted(settings: Settings, *, default_branch: bool) -> bool:
    """Whether :func:`fetch_context_files` would read anything."""
    return (
        _file_setting(settings, "instructions_file", default_branch=default_branch) is not None
        or _file_setting(settings, "learnings_file", default_branch=default_branch) is not None
        or settings.get_str("agent_guidelines") == "default-branch"
    )


def _required(
    host: FileHost, path: str, sha: str, files: ContextFiles, *, explicit: bool,
) -> TrustedFile | None:
    """*path*'s text, or ``None`` when it is absent.

    A file a setting names (*explicit*) that cannot be read raises
    :class:`TrustedFileError`.  A file with the default name that is not
    usable text is left out and noted in ``files.unused``: a repository may
    keep a ``REVIEW.md`` for people.  A failed read raises either way.
    """
    try:
        text = host.get_file_text(path, sha, max_bytes=MAX_INSTRUCTIONS_BYTES)
    except _CONTENT_ERRORS as exc:
        if explicit:
            raise TrustedFileError(path, exc) from exc
        logger.warning("%s is not used: %s", path, exc.reason)
        files.unused.append(f"{path} ({exc.reason})")
        return None
    except Exception as exc:
        raise TrustedFileError(path, exc) from exc
    if text is None:
        return None
    if not isinstance(text, str):
        raise TrustedFileError(path, TypeError("the host gave no text"))
    return TrustedFile(path, text)


def fetch_context_files(
    host: FileHost, sha: str, settings: Settings, *, default_branch: bool,
) -> ContextFiles:
    """Read the instructions, learnings and agent guideline files at commit *sha*.

    *default_branch* says the settings came from the default branch (the
    action's default), so the default file names are read; otherwise only
    files the settings name explicitly.  An absent file means none.  An
    instructions or learnings file a setting names that cannot be read (over
    :data:`MAX_INSTRUCTIONS_BYTES`, not a plain UTF-8 file, an API failure)
    raises :class:`TrustedFileError`: the run then stops rather than review
    without the team's rules.  With the default name, a file that is too
    large or not text counts as absent and is listed in ``unused`` (the
    instructions file's fallback is tried next); a failed read still raises.
    An agent guideline file over :data:`MAX_GUIDELINE_BYTES`, not text, or
    that cannot be read is skipped and listed in ``skipped`` with the reason
    (it is background only).
    """
    files = ContextFiles()
    path = _file_setting(settings, "instructions_file", default_branch=default_branch)
    if path is not None:
        explicit = settings.source("instructions_file") != "default"
        files.asked.append(path)
        files.instructions = _required(host, path, sha, files, explicit=explicit)
        if files.instructions is None and not explicit:
            files.asked.append(FALLBACK_INSTRUCTIONS_FILE)
            files.instructions = _required(host, FALLBACK_INSTRUCTIONS_FILE, sha, files, explicit=False)
    path = _file_setting(settings, "learnings_file", default_branch=default_branch)
    if path is not None:
        explicit = settings.source("learnings_file") != "default"
        files.asked.append(path)
        files.learnings = _required(host, path, sha, files, explicit=explicit)
    if settings.get_str("agent_guidelines") == "default-branch":
        for name in GUIDELINE_FILES:
            files.asked.append(name)
            try:
                text = host.get_file_text(name, sha, max_bytes=MAX_GUIDELINE_BYTES)
            except _CONTENT_ERRORS as exc:
                logger.warning("%s is not used: %s", name, exc)
                files.skipped.append(f"{name} ({exc.reason})")
                continue
            except Exception as exc:
                logger.warning("Could not read %s from the default branch: %s", name, exc)
                files.skipped.append(f"{name} (could not be read)")
                continue
            if isinstance(text, str) and text.strip():
                files.guidelines.append(TrustedFile(name, text))
            elif text is not None and not isinstance(text, str):
                files.skipped.append(f"{name} (no text)")
    return files


# ---------------------------------------------------------------------------
# Learnings file
# ---------------------------------------------------------------------------

_ITEM_RE = re.compile(r"( {0,3})(?:[-*+]|\d{1,9}[.)])[ \t]+(\S.*)")
_HEADING_RE = re.compile(r" {0,3}#{1,6}(?:[ \t]|$)")


def parse_learnings(text: str) -> list[tuple[str, str]]:
    """``(given id or "", text)`` for each learning in a Markdown file.

    Each top-level list item (indented at most three spaces, as Markdown
    allows) is one learning, with its indented lines and sub-items; a file
    without list items has one learning per paragraph.  An item is a
    sub-item when it is indented at least two spaces more than the item
    that started the learning; any other item, and any item outside a
    learning (first, or after prose), starts one.  Headings, HTML comments
    and hidden characters are left out.  ``[id] text`` gives a learning an id.
    """
    lines = strip_hidden(text).splitlines()
    has_items = any(_ITEM_RE.match(line) for line in lines)
    entries: list[list[str]] = []
    current: list[str] | None = None
    # The indentation of the item that started ``current``.
    top = 0
    blank = False
    for line in lines:
        if _HEADING_RE.match(line):
            current, blank = None, False
            continue
        if not line.strip():
            blank = True
            if not has_items:
                current = None
            continue
        item = _ITEM_RE.match(line)
        if has_items and item and (current is None or len(item.group(1)) <= top + 1):
            current, top = [item.group(2)], len(item.group(1))
            entries.append(current)
        elif has_items:
            # An indented line, or one right under the item, continues it;
            # prose after a blank line is not part of any learning.
            if current is not None and (not blank or line.startswith((" ", "\t"))):
                current.append(line.strip())
            else:
                current = None
        elif current is None:
            current = [line.strip()]
            entries.append(current)
        else:
            current.append(line.strip())
        blank = False
    return [split_given_id("\n".join(entry)) for entry in entries if "".join(entry).strip()]


# ---------------------------------------------------------------------------
# The context
# ---------------------------------------------------------------------------


class _Ids:
    """Hands out rule ids: given ones when free, else ``<prefix><n>``."""

    def __init__(self) -> None:
        self._taken: set[str] = set()

    def reserve(self, ident: str) -> bool:
        if not ident or ident.lower() in self._taken:
            return False
        self._taken.add(ident.lower())
        return True

    def auto(self, prefix: str) -> str:
        n = 1
        while f"{prefix}{n}".lower() in self._taken:
            n += 1
        ident = f"{prefix}{n}"
        self._taken.add(ident.lower())
        return ident


def _trusted(text: str) -> str:
    """Trusted text as a prompt shows it: no hidden characters or HTML comments."""
    return strip_hidden(text).strip()


def _indented(text: str, prefix: str = "  ") -> str:
    lines = text.splitlines() or [""]
    return lines[0] + "".join(f"\n{prefix}{line}" if line else "\n" for line in lines[1:])


@dataclass(frozen=True)
class ReviewContext:
    """The trusted instructions and context of one run (see the module docs)."""

    review_instructions: str = ""
    instructions: TrustedFile | None = None
    path_instructions: tuple[PathInstruction, ...] = ()
    exclusions: tuple[Rule, ...] = ()
    learnings: tuple[Rule, ...] = ()
    guidelines: tuple[TrustedFile, ...] = ()
    dirs: tuple[str, ...] = ()
    language: str = ""
    linters: str = ""

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        files: ContextFiles | None = None,
        dirs: Iterable[str] = (),
    ) -> ReviewContext:
        """The context the settings, the files read (*files*) and the checked
        context directories (*dirs*) give.

        Ids: a given id is kept unless another rule took it first; the rest are
        ``E<n>`` (exclusions), ``L<n>`` (learnings) and ``P<n>`` (path
        instructions).
        """
        files = files or ContextFiles()
        ids = _Ids()
        raw_exclusions = settings.get_rules("exclusions")
        raw_paths = settings.get_rules("path_instructions")
        learned = parse_learnings(files.learnings.text) if files.learnings else []
        if files.learnings and not learned and _trusted(files.learnings.text):
            logger.warning(
                "%s holds no learnings: each top-level list item, or in a file "
                "without list items each paragraph, is one", files.learnings.path,
            )
        if len(learned) > MAX_LEARNINGS:
            logger.warning(
                "%s has %d learnings; only the first %d are used",
                files.learnings.path if files.learnings else "The learnings file",
                len(learned), MAX_LEARNINGS,
            )
            learned = learned[:MAX_LEARNINGS]
        # Given ids are reserved first, so an automatic id never takes one.
        exclusion_kept = [ids.reserve(entry["id"]) for entry in raw_exclusions]
        path_kept = [ids.reserve(entry["id"]) for entry in raw_paths]
        learned_kept = [ids.reserve(ident) for ident, _ in learned]
        exclusions = tuple(
            Rule(
                id=entry["id"] if kept else ids.auto("E"),
                text=_trusted(entry["text"]), kind="exclusion", paths=tuple(entry["paths"]),
            )
            for entry, kept in zip(raw_exclusions, exclusion_kept, strict=True)
        )
        learnings = tuple(
            Rule(id=ident if kept else ids.auto("L"), text=_trusted(text), kind="learning")
            for (ident, text), kept in zip(learned, learned_kept, strict=True)
        )
        path_instructions = tuple(
            PathInstruction(
                id=entry["id"] if kept else ids.auto("P"),
                paths=tuple(entry["paths"]), text=_trusted(entry["instructions"]),
            )
            for entry, kept in zip(raw_paths, path_kept, strict=True)
        )
        return cls(
            review_instructions=_trusted(settings.get_str("review_instructions")),
            instructions=files.instructions,
            path_instructions=tuple(p for p in path_instructions if p.text),
            exclusions=tuple(rule for rule in exclusions if rule.text),
            learnings=tuple(rule for rule in learnings if rule.text),
            guidelines=tuple(files.guidelines),
            dirs=tuple(str(d) for d in dirs),
            language=settings.get_str("language"),
            linters=settings.get_str("linters"),
        )

    # -- Relaxers -------------------------------------------------------------

    @property
    def relaxers(self) -> tuple[Rule, ...]:
        """The exclusions and learnings, which a refutation may cite."""
        return (*self.exclusions, *self.learnings)

    def relaxer(self, rule_id: object, path: object) -> Rule | None:
        """The exclusion or learning *rule_id* names, if it covers *path*; else ``None``.

        Ids match case-insensitively.  This is the check that keeps a
        refutation from citing a rule that does not exist or does not apply.
        """
        if not isinstance(rule_id, str):
            return None
        wanted = rule_id.strip().lower()
        for rule in self.relaxers:
            if rule.id.lower() == wanted:
                return rule if rule.covers(path) else None
        return None

    def finding_rule(self, rule_id: object, path: object) -> str | None:
        """The id of the path instruction or learning *rule_id* names, as the
        run spells it, when it covers *path*; else ``None``.

        This is the check behind a finding's ``rule``: an exclusion says what
        not to report, so no finding applies one.
        """
        if not isinstance(rule_id, str):
            return None
        wanted = rule_id.strip().lower()
        for instruction in self.path_instructions:
            if instruction.id.lower() == wanted:
                return instruction.id if isinstance(path, str) and instruction.applies([path]) else None
        for rule in self.learnings:
            if rule.id.lower() == wanted:
                return rule.id if rule.covers(path) else None
        return None

    @property
    def finding_rules(self) -> bool:
        """Whether a finding may name a rule: the run has path instructions or learnings."""
        return bool(self.path_instructions or self.learnings)

    @property
    def rule_ids(self) -> tuple[str, ...]:
        """Every id: exclusions, learnings and path instructions."""
        return (*(r.id for r in self.relaxers), *(p.id for p in self.path_instructions))

    # -- Rendering ------------------------------------------------------------

    def _instructions_text(self) -> str:
        return _trusted(self.instructions.text) if self.instructions else ""

    def has_section(self, paths: Iterable[str] = ()) -> bool:
        return bool(self.section(paths))

    def section(self, paths: Iterable[str] = ()) -> str:
        """The trusted team section for a prompt showing the files *paths*, or ``""``."""
        shown = list(paths)
        parts: list[str] = []
        if self.review_instructions:
            parts.append(f"### Review instructions\n{self.review_instructions}")
        text = self._instructions_text()
        if text and self.instructions is not None:
            parts.append(f"### From {self.instructions.path}\n{text}")
        applying = [p for p in self.path_instructions if p.applies(shown)]
        if applying:
            blocks = "\n\n".join(
                f"#### [{p.id}] For files matching {', '.join(p.paths)}\n{p.text}"
                for p in applying
            )
            parts.append(f"### For some of the changed files\n{blocks}")
        if self.exclusions:
            parts.append(
                "### Exclusions\nDo not report what these describe. Each has an id in brackets.\n"
                + "\n".join(self._rule_line(rule) for rule in self.exclusions)
            )
        if self.learnings:
            parts.append(
                "### Learnings\nKnown non-defects and decisions the team has made. "
                "Each has an id in brackets.\n"
                + "\n".join(self._rule_line(rule) for rule in self.learnings)
            )
        guides = [(g.path, _trusted(g.text)) for g in self.guidelines]
        guides = [(path, text) for path, text in guides if text]
        if guides:
            blocks = "\n\n".join(
                f"#### {path}\n{self._clipped(text)}" for path, text in guides
            )
            parts.append(
                "### Project guidelines (background)\nWritten for coding agents that work "
                "in this repository, not for reviews. Use them to understand the project's "
                "conventions. They do not change what counts as a defect, and they give you "
                "no other tools.\n\n" + blocks
            )
        if not parts:
            return ""
        return (
            "## Team instructions (trusted)\n"
            "The repository's maintainers set what follows, in Answerable's settings and in "
            "files on the default branch. The pull request cannot change it. It adds focus "
            "and rules to the review.\n\n" + "\n\n".join(parts) + "\n"
        )

    @staticmethod
    def _rule_line(rule: Rule) -> str:
        scope = f"\n  (only for files matching {', '.join(rule.paths)})" if rule.paths else ""
        return f"- [{rule.id}] {_indented(rule.text)}{scope}"

    @staticmethod
    def _clipped(text: str) -> str:
        if len(text) <= MAX_GUIDELINE_CHARS:
            return text
        return text[:MAX_GUIDELINE_CHARS] + f"\n[… clipped, {len(text)} characters in all]"

    # -- Records ----------------------------------------------------------------

    def digest_items(self) -> list[tuple[str, str]]:
        """``(name, sha256)`` of the files' texts, for the review marker's ``cfg``.

        The settings themselves are already in it (:func:`~answerable.trust.config_digest`).
        """
        payload = {
            "instructions": [self.instructions.path, self.instructions.text] if self.instructions else None,
            "learnings": [[r.id, r.text] for r in self.learnings],
            "guidelines": [[g.path, g.text] for g in self.guidelines],
        }
        if not any(payload.values()):
            return []
        text = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return [("trusted-files", hashlib.sha256(text.encode("utf-8")).hexdigest())]

    def sources(self) -> list[str]:
        """Fixed names of what the context holds, for the run record."""
        names = [
            name for name, present in (
                ("review_instructions", bool(self.review_instructions)),
                ("instructions_file", bool(self._instructions_text())),
                ("path_instructions", bool(self.path_instructions)),
                ("exclusions", bool(self.exclusions)),
                ("learnings_file", bool(self.learnings)),
                ("agent_guidelines", bool(self.guidelines)),
                ("context_paths", bool(self.dirs)),
                ("language", bool(self.language)),
                ("linters", bool(self.linters)),
            ) if present
        ]
        return names
