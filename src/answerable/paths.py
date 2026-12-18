"""Path globs, and the files a pull request should not change unnoticed.

A *sensitive* file is one whose change alters how the repository builds,
deploys, reviews or resolves dependencies: workflows and actions, the
settings and instruction files Answerable reads, ``CODEOWNERS``, git
attributes and submodules, and lockfiles.  A review lists the sensitive files a
pull request changes (``sensitive_paths_policy``), and never posts a one-click
code suggestion on one.

Globs: ``**`` matches any number of directories, ``*`` and ``?`` stay within
one path segment, a pattern without ``/`` matches a file name at any depth,
a leading ``/`` anchors a pattern at the repository root, and a trailing
``/`` matches everything below a directory.  Matching ignores case.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field

# Lockfiles of the common package managers, by file name.
LOCKFILES: tuple[str, ...] = (
    "package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml",
    "bun.lock", "bun.lockb", "deno.lock", "poetry.lock", "Pipfile.lock", "pdm.lock",
    "uv.lock", "Cargo.lock", "Gemfile.lock", "composer.lock", "go.sum", "flake.lock",
    "Podfile.lock", "packages.lock.json", "mix.lock", "pubspec.lock",
    "gradle.lockfile", "Package.resolved",
)

BUILTIN_SENSITIVE: tuple[str, ...] = (
    ".github/workflows/**",
    ".github/actions/**",
    "answerable.toml",
    "REVIEW.md",
    ".github/answerable/**",
    "CLAUDE.md",
    "AGENTS.md",
    ".github/copilot-instructions.md",
    "CODEOWNERS",
    ".gitattributes",
    ".gitmodules",
    *LOCKFILES,
)


def compile_glob(pattern: str) -> re.Pattern[str]:
    """A regex that fully matches the repository paths *pattern* names."""
    text = pattern.strip()
    anchored = text.startswith("/") or "/" in text.rstrip("/")
    text = text.lstrip("/")
    if text.endswith("/"):
        text += "**"
    out: list[str] = []
    i = 0
    while i < len(text):
        if text.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif text.startswith("/**", i) and i + 3 == len(text):
            out.append("(?:/.*)?")
            i += 3
        elif text.startswith("**", i):
            out.append(".*")
            i += 2
        elif text[i] == "*":
            out.append("[^/]*")
            i += 1
        elif text[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(text[i]))
            i += 1
    prefix = "" if anchored else "(?:.*/)?"
    return re.compile(prefix + "".join(out), re.IGNORECASE | re.DOTALL)


@dataclass(frozen=True)
class PathMatcher:
    """Matches paths against a set of globs."""

    patterns: tuple[str, ...] = ()
    _compiled: tuple[re.Pattern[str], ...] = field(default=(), repr=False, compare=False)

    @classmethod
    def of(cls, patterns: Iterable[str]) -> PathMatcher:
        unique = tuple(dict.fromkeys(p.strip() for p in patterns if p.strip()))
        return cls(unique, tuple(compile_glob(p) for p in unique))

    def matches(self, path: str) -> bool:
        clean = path.lstrip("/")
        return any(rx.fullmatch(clean) for rx in self._compiled)

    def select(self, paths: Iterable[str]) -> list[str]:
        """The matching *paths*, in order, each once."""
        return [p for p in dict.fromkeys(paths) if self.matches(p)]


def sensitive_matcher(extra: Iterable[str] = (), config_path: str | None = None) -> PathMatcher:
    """The built-in sensitive globs plus *extra*, and *config_path* when given."""
    patterns = [*BUILTIN_SENSITIVE, *extra]
    if config_path:
        patterns.append("/" + config_path.lstrip("/"))
    return PathMatcher.of(patterns)


DEFAULT_SENSITIVE = sensitive_matcher()
