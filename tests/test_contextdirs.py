"""Context directories: what the sessions may also read (answerable.contextdirs)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from answerable.contextdirs import ContextPathError, check_context_dir, resolve_context_dirs


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    """``work`` (the working directory), ``lib`` beside it, and a home and a runner temp."""
    for name in ("work/sub", "lib/inner", "home/projects/shared", "home/.ssh", "rt/job", "runner"):
        (tmp_path / name).mkdir(parents=True)
    (tmp_path / "runner" / ".runner").write_text("{}")
    (tmp_path / "file.txt").write_text("x")
    return tmp_path


def _env(tree: Path) -> dict[str, str]:
    return {"HOME": str(tree / "home"), "RUNNER_TEMP": str(tree / "rt")}


def _check(tree: Path, value: str | Path) -> Path:
    return check_context_dir(str(value), cwd=tree / "work", environ=_env(tree))


class TestAllowed:
    def test_a_directory_beside_the_checkout(self, tree: Path) -> None:
        assert _check(tree, tree / "lib") == Path(os.path.realpath(tree / "lib"))

    def test_a_relative_path_is_taken_from_the_working_directory(self, tree: Path) -> None:
        assert _check(tree, "../lib/inner") == Path(os.path.realpath(tree / "lib" / "inner"))

    def test_a_project_in_the_home_directory(self, tree: Path) -> None:
        assert _check(tree, tree / "home" / "projects" / "shared").name == "shared"

    def test_a_symlink_outside_the_checkout_resolves_to_its_target(self, tree: Path) -> None:
        (tree / "lib-link").symlink_to(tree / "lib")
        assert _check(tree, tree / "lib-link") == Path(os.path.realpath(tree / "lib"))

    def test_each_directory_once_in_order(self, tree: Path) -> None:
        (tree / "lib-link").symlink_to(tree / "lib")
        dirs = resolve_context_dirs(
            [str(tree / "lib"), str(tree / "lib-link"), str(tree / "lib" / "inner")],
            cwd=tree / "work", environ=_env(tree),
        )
        assert [d.name for d in dirs] == ["lib", "inner"]


class TestRefused:
    """Attack and mistake cases: each ends the run (the CLI fails closed)."""

    def test_the_working_directory(self, tree: Path) -> None:
        with pytest.raises(ContextPathError, match="working directory"):
            _check(tree, tree / "work")

    def test_dot(self, tree: Path) -> None:
        with pytest.raises(ContextPathError):
            _check(tree, ".")

    def test_inside_the_working_directory(self, tree: Path) -> None:
        with pytest.raises(ContextPathError, match="working directory"):
            _check(tree, "sub")

    def test_above_the_working_directory(self, tree: Path) -> None:
        with pytest.raises(ContextPathError, match="holds the working directory"):
            _check(tree, tree)

    def test_a_path_through_the_working_directory(self, tree: Path) -> None:
        # work/../lib names lib, but its first step is the pull request's.
        with pytest.raises(ContextPathError, match="working directory"):
            _check(tree, tree / "work" / ".." / "lib")

    def test_a_symlink_in_the_checkout_pointing_out(self, tree: Path) -> None:
        (tree / "work" / "escape").symlink_to(tree / "lib")
        with pytest.raises(ContextPathError, match="working directory"):
            _check(tree, tree / "work" / "escape")

    def test_a_symlink_outside_pointing_into_the_checkout(self, tree: Path) -> None:
        (tree / "into").symlink_to(tree / "work" / "sub")
        with pytest.raises(ContextPathError, match="leads into the working directory"):
            _check(tree, tree / "into")

    def test_a_symlinked_working_directory_is_seen_through(self, tree: Path) -> None:
        (tree / "work-link").symlink_to(tree / "work")
        with pytest.raises(ContextPathError):
            check_context_dir(str(tree / "work" / "sub"), cwd=tree / "work-link", environ=_env(tree))

    def test_missing(self, tree: Path) -> None:
        with pytest.raises(ContextPathError, match="not a directory"):
            _check(tree, tree / "nope")

    def test_a_file(self, tree: Path) -> None:
        with pytest.raises(ContextPathError, match="not a directory"):
            _check(tree, tree / "file.txt")

    def test_empty(self, tree: Path) -> None:
        with pytest.raises(ContextPathError):
            _check(tree, "  ")

    def test_the_home_directory(self, tree: Path) -> None:
        with pytest.raises(ContextPathError, match="home directory"):
            _check(tree, tree / "home")

    def test_a_hidden_directory_in_home(self, tree: Path) -> None:
        with pytest.raises(ContextPathError, match="hidden directory"):
            _check(tree, tree / "home" / ".ssh")

    def test_above_home(self, tree: Path) -> None:
        env = {"HOME": str(tree / "lib" / "inner")}
        with pytest.raises(ContextPathError, match="home directory"):
            check_context_dir(str(tree / "lib"), cwd=tree / "work", environ=env)

    @pytest.mark.parametrize("where", ["rt", "rt/job"])
    def test_runner_temp_and_inside_it(self, tree: Path, where: str) -> None:
        with pytest.raises(ContextPathError, match="RUNNER_TEMP"):
            _check(tree, tree / where)

    def test_above_runner_temp(self, tree: Path) -> None:
        env = {"RUNNER_TEMP": str(tree / "lib" / "inner")}
        with pytest.raises(ContextPathError, match="RUNNER_TEMP"):
            check_context_dir(str(tree / "lib"), cwd=tree / "work", environ=env)

    def test_a_runners_own_directory(self, tree: Path) -> None:
        with pytest.raises(ContextPathError, match="runner"):
            _check(tree, tree / "runner")

    @pytest.mark.parametrize("path", ["/", "/etc", "/usr", "/tmp", "/home", "/var"])
    def test_a_system_directory(self, tree: Path, path: str) -> None:
        if not Path(path).is_dir():
            pytest.skip(f"{path} does not exist here")
        with pytest.raises(ContextPathError):
            _check(tree, path)

    @pytest.mark.parametrize("path", ["/etc/ssl", "/proc/self", "/dev/shm"])
    def test_inside_a_secret_tree(self, tree: Path, path: str) -> None:
        if not Path(path).is_dir():
            pytest.skip(f"{path} does not exist here")
        with pytest.raises(ContextPathError):
            _check(tree, path)

    def test_a_symlink_to_a_system_directory(self, tree: Path) -> None:
        (tree / "etc-link").symlink_to("/etc")
        with pytest.raises(ContextPathError):
            _check(tree, tree / "etc-link")

    def test_resolve_stops_at_the_first_bad_one(self, tree: Path) -> None:
        with pytest.raises(ContextPathError, match="nope"):
            resolve_context_dirs(
                [str(tree / "lib"), str(tree / "nope")], cwd=tree / "work", environ=_env(tree),
            )
