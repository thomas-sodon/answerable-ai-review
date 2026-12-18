"""Path globs and the built-in sensitive paths."""

from __future__ import annotations

import pytest

from answerable.paths import (
    BUILTIN_SENSITIVE,
    DEFAULT_SENSITIVE,
    LOCKFILES,
    PathMatcher,
    compile_glob,
    sensitive_matcher,
)


@pytest.mark.parametrize("pattern,path,matches", [
    ("*.py", "a.py", True),
    ("*.py", "src/deep/a.py", True),  # no "/": a file name at any depth
    ("*.py", "a.pyc", False),
    ("src/*.py", "src/a.py", True),
    ("src/*.py", "src/deep/a.py", False),  # "*" stays in one segment
    ("src/*.py", "lib/src/a.py", False),  # an inner "/" anchors at the root
    ("src/**/*.py", "src/a.py", True),
    ("src/**/*.py", "src/x/y/a.py", True),
    ("docs/", "docs/a/b.md", True),  # a trailing "/" matches below a directory
    ("docs/", "other/docs/a.md", True),  # ... unanchored, at any depth
    ("/docs/", "other/docs/a.md", False),  # a leading "/" anchors
    (".github/workflows/**", ".github/workflows/ci.yml", True),
    (".github/workflows/**", ".github/workflows", True),
    (".github/workflows/**", "x/.github/workflows/ci.yml", False),
    ("a?c", "abc", True),
    ("a?c", "a/c", False),
    ("Cargo.lock", "crates/x/CARGO.LOCK", True),  # case is ignored
    ("[x]", "[x]", True),  # no character classes: brackets are literal
    ("[x]", "x", False),
])
def test_globs(pattern: str, path: str, matches: bool) -> None:
    assert (compile_glob(pattern).fullmatch(path) is not None) is matches


def test_matcher_ignores_a_leading_slash_and_blank_patterns() -> None:
    matcher = PathMatcher.of(["", "  ", "src/*.py"])
    assert matcher.patterns == ("src/*.py",)
    assert matcher.matches("/src/a.py")
    assert matcher.select(["src/a.py", "b.py", "src/a.py", "src/c.py"]) == ["src/a.py", "src/c.py"]


@pytest.mark.parametrize("path", [
    ".github/workflows/release.yml",
    ".github/actions/setup/action.yml",
    "answerable.toml",
    "REVIEW.md",
    ".github/answerable/learnings.md",
    "CLAUDE.md",
    "packages/web/CLAUDE.md",
    "AGENTS.md",
    ".github/copilot-instructions.md",
    "CODEOWNERS",
    ".github/CODEOWNERS",
    "docs/CODEOWNERS",
    ".gitattributes",
    ".gitmodules",
    "package-lock.json",
    "web/yarn.lock",
    "go.sum",
    "Cargo.lock",
    "uv.lock",
])
def test_builtin_sensitive_paths(path: str) -> None:
    assert DEFAULT_SENSITIVE.matches(path)


@pytest.mark.parametrize("path", [
    "src/app.py", "README.md", "docs/workflows/ci.md", "github/workflows/x.yml", "lock.json",
    "package.json", "Cargo.toml", "my.gitattributes.bak",
])
def test_ordinary_paths_are_not_sensitive(path: str) -> None:
    assert not DEFAULT_SENSITIVE.matches(path)


def test_every_lockfile_is_builtin() -> None:
    assert set(LOCKFILES) <= set(BUILTIN_SENSITIVE)


def test_extra_patterns_and_the_config_path_are_added() -> None:
    matcher = sensitive_matcher(["deploy/**", "*.tf"], config_path="ci/review.toml")
    assert matcher.matches("deploy/prod/values.yaml")
    assert matcher.matches("infra/main.tf")
    assert matcher.matches("ci/review.toml")
    assert not matcher.matches("other/ci/review.toml")
    assert matcher.matches(".github/workflows/ci.yml")  # built-ins stay
