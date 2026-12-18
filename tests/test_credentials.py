"""S9: credentials readable where Claude sessions run are found before any session."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from answerable import credentials
from answerable.credentials import CREDENTIAL_FILE_VARS, Exposure, find_exposed_credentials

TOKEN = "ghs_notarealtoken0000000000000000000000"
CHECKOUT_CONFIG = f"""[core]
\trepositoryformatversion = 0
[remote "origin"]
\turl = https://github.com/owner/repo
[http "https://github.com/"]
\textraheader = AUTHORIZATION: basic {TOKEN}
"""
CLEAN_CONFIG = """[core]
\tbare = false
[remote "origin"]
\turl = https://github.com/owner/repo
"""
HEADER = "an http extraheader with an Authorization header"


def _repo(root: Path, config: str = CLEAN_CONFIG) -> Path:
    git = root / ".git"
    git.mkdir(parents=True)
    (git / "config").write_text(config, encoding="utf-8")
    return git


def _not_utf8_dir(parent: Path, raw: bytes) -> str:
    """Make the directory named *raw* (not UTF-8) in *parent*; its name as
    Python's file system calls take it (skips where no such name can be made)."""
    name = os.fsdecode(raw)
    try:
        (parent / name).mkdir(parents=True)
    except (OSError, UnicodeEncodeError):
        pytest.skip("the file system takes no such name")
    return name


def _found(root: Path, environ: dict[str, str] | None = None, *extra: Path) -> list[tuple[str, str]]:
    return [(e.where, e.what) for e in find_exposed_credentials([root, *extra], environ or {})]


class TestGitConfig:
    def test_clean_checkout(self, tmp_path: Path) -> None:
        _repo(tmp_path)
        assert _found(tmp_path) == []

    def test_no_repository(self, tmp_path: Path) -> None:
        assert _found(tmp_path) == []

    def test_persisted_checkout_token(self, tmp_path: Path) -> None:
        _repo(tmp_path, CHECKOUT_CONFIG)
        assert _found(tmp_path) == [(".git/config", HEADER)]

    @pytest.mark.parametrize("line", [
        "\textraHeader = Authorization: bearer x",
        '\textraheader = "AUTHORIZATION: basic x"',
        "extraheader=authorization:x",
        '[http "https://github.com/"] extraheader = AUTHORIZATION: basic x',
    ])
    def test_spellings_git_accepts(self, tmp_path: Path, line: str) -> None:
        _repo(tmp_path, f'[http "https://github.com/"]\n{line}\n')
        assert _found(tmp_path) == [(".git/config", HEADER)]

    def test_another_header_is_not_a_credential(self, tmp_path: Path) -> None:
        _repo(tmp_path, '[http]\n\textraheader = X-Trace: 1\n')
        assert _found(tmp_path) == []

    @pytest.mark.parametrize("url", [
        "https://x-access-token:secret@github.com/owner/repo",
        'https://user:pass@ghe.example.com/owner/repo.git',
    ])
    def test_remote_url_with_a_password(self, tmp_path: Path, url: str) -> None:
        _repo(tmp_path, f'[remote "origin"]\n\turl = {url}\n')
        assert _found(tmp_path) == [(".git/config", "a remote URL with a password in it")]

    def test_push_url_with_a_password(self, tmp_path: Path) -> None:
        _repo(tmp_path, '[remote "origin"]\n\tpushurl = https://u:p@github.com/o/r\n')
        assert len(_found(tmp_path)) == 1

    @pytest.mark.parametrize("url", [
        "https://github.com/o/r", "git@github.com:o/r.git", "ssh://git@github.com/o/r.git",
        "git+ssh://git@ghe.example.com/o/r",
    ])
    def test_urls_without_a_password(self, tmp_path: Path, url: str) -> None:
        _repo(tmp_path, f'[remote "origin"]\n\turl = {url}\n')
        assert _found(tmp_path) == []

    @pytest.mark.parametrize("config", [
        # What `git clone https://$TOKEN@github.com/...` writes: GitHub takes a
        # token as the user name, so a user name that looks like one counts.
        f'[remote "origin"]\n\turl = https://{TOKEN}@github.com/o/r.git\n',
        f'[remote "origin"]\n\turl = https://{TOKEN}:@github.com/o/r.git\n',
        # What `git config url.<url>.insteadOf https://github.com/` writes.
        f'[url "https://x-access-token:{TOKEN}@github.com/"]\n\tinsteadOf = https://github.com/\n',
        f'[url "https://{TOKEN}@github.com/"]\n\tinsteadOf = https://github.com/\n',
        f'[url "https://github.com/"]\n\tpushInsteadOf = https://{TOKEN}@github.com/\n',
        '[http]\n\tproxy = http://user:hunter2@proxy.example.com:3128\n',
        f'[remote "origin"]\n\turl = "ftps://{TOKEN}@files.example.com/r"\n',
        # Twenty characters or more, whatever they are.
        '[remote "origin"]\n\turl = https://abcdefghij0123456789@git.example.com/r\n',
        '[remote "origin"]\n\turl = https://%61bcdefghij012345678@git.example.com/r\n',
        # Shorter, but a token pattern knows it.
        '[remote "origin"]\n\turl = https://sk-ant-abcdefgh@git.example.com/r\n',
        # A token in an Azure DevOps URL, which does not name the organization.
        f'[remote "origin"]\n\turl = https://{TOKEN}@dev.azure.com/myorg/proj/_git/repo\n',
        # Every URL in the file is looked at.
        '[remote "a"]\n\turl = https://user@github.com/o/r\n'
        f'[remote "b"]\n\turl = https://{TOKEN}@github.com/o/r\n',
    ])
    def test_other_urls_with_credentials(self, tmp_path: Path, config: str) -> None:
        _repo(tmp_path, config)
        assert _found(tmp_path) == [(".git/config", "a URL with credentials in it")]

    @pytest.mark.parametrize("url", [
        # A plain user name is no token: no token format is this short.
        "https://user@github.com/o/r",
        '"ftps://user@files.example.com/r"',
        # The clone URLs Bitbucket and Azure DevOps show.
        "https://someuser@bitbucket.org/someuser/repo.git",
        "https://myorg@dev.azure.com/myorg/proj/_git/repo",
        "https://a-rather-long-organization@dev.azure.com/a-rather-long-organization/p/_git/r",
    ])
    def test_urls_with_a_plain_user_name(self, tmp_path: Path, url: str) -> None:
        _repo(tmp_path, f'[remote "origin"]\n\turl = {url}\n')
        assert _found(tmp_path) == []

    def test_a_url_section_without_credentials(self, tmp_path: Path) -> None:
        _repo(tmp_path, '[url "git@github.com:"]\n\tinsteadOf = https://github.com/\n')
        assert _found(tmp_path) == []

    def test_submodule_configs(self, tmp_path: Path) -> None:
        git = _repo(tmp_path)
        module = git / "modules" / "lib" / "nested"
        module.mkdir(parents=True)
        (module / "config").write_text(CHECKOUT_CONFIG, encoding="utf-8")
        assert _found(tmp_path) == [(".git/modules/lib/nested/config", HEADER)]

    def test_worktree_config(self, tmp_path: Path) -> None:
        git = _repo(tmp_path)
        (git / "config.worktree").write_text(CHECKOUT_CONFIG, encoding="utf-8")
        assert _found(tmp_path) == [(".git/config.worktree", HEADER)]

    def test_gitdir_file_inside_the_root(self, tmp_path: Path) -> None:
        real_git = tmp_path / "store" / "repo.git"
        real_git.mkdir(parents=True)
        (real_git / "config").write_text(CHECKOUT_CONFIG, encoding="utf-8")
        (tmp_path / ".git").write_text("gitdir: store/repo.git\n", encoding="utf-8")
        assert _found(tmp_path) == [("store/repo.git/config", HEADER)]

    # git writes these paths as its bytes: read for show (U+FFFD), a name that
    # is not UTF-8 named no file, and the credential in it was not found.
    def test_a_gitdir_whose_name_is_not_utf8(self, tmp_path: Path) -> None:
        name = _not_utf8_dir(tmp_path / "store", b"caf\xe9.git")
        (tmp_path / "store" / name / "config").write_text(CHECKOUT_CONFIG, encoding="utf-8")
        (tmp_path / ".git").write_bytes(b"gitdir: store/caf\xe9.git\n")
        assert _found(tmp_path) == [(f"store/{name}/config", HEADER)]

    def test_a_commondir_whose_name_is_not_utf8(self, tmp_path: Path) -> None:
        git = _repo(tmp_path)
        name = _not_utf8_dir(tmp_path, b"caf\xe9.git")
        (tmp_path / name / "config").write_text(CHECKOUT_CONFIG, encoding="utf-8")
        (git / "commondir").write_bytes(b"../caf\xe9.git\n")
        assert _found(tmp_path) == [(f"{name}/config", HEADER)]

    def test_an_include_whose_name_is_not_utf8(self, tmp_path: Path) -> None:
        git = _repo(tmp_path)
        name = _not_utf8_dir(git, b"caf\xe9")
        (git / name / "creds.config").write_text(CHECKOUT_CONFIG, encoding="utf-8")
        (git / "config").write_bytes(b"[include]\n\tpath = caf\xe9/creds.config\n")
        assert _found(tmp_path) == [(f".git/{name}/creds.config", HEADER)]

    def test_gitdir_outside_every_root_cannot_be_read(self, tmp_path: Path) -> None:
        outside = tmp_path / "outside" / "repo.git"
        outside.mkdir(parents=True)
        (outside / "config").write_text(CHECKOUT_CONFIG, encoding="utf-8")
        root = tmp_path / "checkout"
        root.mkdir()
        (root / ".git").write_text(f"gitdir: {outside}\n", encoding="utf-8")
        assert _found(root) == []

    def test_a_symlinked_config_counts_where_it_appears(self, tmp_path: Path) -> None:
        # Whether a session follows the link is up to Claude Code: fail closed.
        outside = tmp_path / "secret.config"
        outside.write_text(CHECKOUT_CONFIG, encoding="utf-8")
        root = tmp_path / "checkout"
        git = root / ".git"
        git.mkdir(parents=True)
        (git / "config").symlink_to(outside)
        assert _found(root) == [(".git/config", HEADER)]

    def test_an_include_inside_the_root_is_followed(self, tmp_path: Path) -> None:
        git = _repo(tmp_path, '[include]\n\tpath = creds.config\n')
        (git / "creds.config").write_text(CHECKOUT_CONFIG, encoding="utf-8")
        assert _found(tmp_path) == [(".git/creds.config", HEADER)]

    def test_an_include_outside_the_root_cannot_be_read(self, tmp_path: Path) -> None:
        # actions/checkout v6 keeps the token in a file under RUNNER_TEMP.
        temp = tmp_path / "_temp"
        temp.mkdir()
        (temp / "git-credentials.config").write_text(CHECKOUT_CONFIG, encoding="utf-8")
        root = tmp_path / "checkout"
        _repo(root, f'[includeIf "gitdir:{root}/.git"]\n\tpath = {temp}/git-credentials.config\n')
        assert _found(root) == []

    def test_include_loops_end(self, tmp_path: Path) -> None:
        git = _repo(tmp_path, "[include]\n\tpath = config\n")
        (git / "a").write_text("[include]\n\tpath = b\n", encoding="utf-8")
        (git / "b").write_text("[include]\n\tpath = a\n", encoding="utf-8")
        assert _found(tmp_path) == []

    def test_unreadable_config_is_skipped(self, tmp_path: Path) -> None:
        git = _repo(tmp_path, CHECKOUT_CONFIG)
        if os.geteuid() == 0:
            pytest.skip("root reads every file")
        (git / "config").chmod(0)
        try:
            assert _found(tmp_path) == []
        finally:
            (git / "config").chmod(0o600)


class TestOtherCheckouts:
    """Another checkout inside the working directory (``actions/checkout``
    with ``path:``) keeps its token in its own ``.git/config``."""

    def test_a_nested_checkout_without_one_at_the_top(self, tmp_path: Path) -> None:
        _repo(tmp_path / "tools", CHECKOUT_CONFIG)
        assert _found(tmp_path) == [("tools/.git/config", HEADER)]

    def test_a_nested_checkout_under_a_clean_one(self, tmp_path: Path) -> None:
        _repo(tmp_path)
        _repo(tmp_path / "base", CHECKOUT_CONFIG)
        _repo(tmp_path / "clean")
        assert _found(tmp_path) == [("base/.git/config", HEADER)]

    def test_both_are_reported(self, tmp_path: Path) -> None:
        _repo(tmp_path, CHECKOUT_CONFIG)
        _repo(tmp_path / "tools", CHECKOUT_CONFIG)
        assert _found(tmp_path) == [(".git/config", HEADER), ("tools/.git/config", HEADER)]

    def test_a_nested_gitdir_file(self, tmp_path: Path) -> None:
        store = tmp_path / "store" / "base.git"
        store.mkdir(parents=True)
        (store / "config").write_text(CHECKOUT_CONFIG, encoding="utf-8")
        (tmp_path / "base").mkdir()
        (tmp_path / "base" / ".git").write_text("gitdir: ../store/base.git\n", encoding="utf-8")
        assert _found(tmp_path) == [("store/base.git/config", HEADER)]

    def test_a_submodule_is_reported_once(self, tmp_path: Path) -> None:
        git = _repo(tmp_path)
        module = git / "modules" / "lib"
        module.mkdir(parents=True)
        (module / "config").write_text(CHECKOUT_CONFIG, encoding="utf-8")
        (tmp_path / "lib").mkdir()
        (tmp_path / "lib" / ".git").write_text("gitdir: ../.git/modules/lib\n", encoding="utf-8")
        assert _found(tmp_path) == [(".git/modules/lib/config", HEADER)]

    def test_four_levels_down(self, tmp_path: Path) -> None:
        _repo(tmp_path / "a" / "b" / "c" / "d", CHECKOUT_CONFIG)
        assert _found(tmp_path) == [("a/b/c/d/.git/config", HEADER)]

    def test_not_five_levels_down(self, tmp_path: Path) -> None:
        _repo(tmp_path / "a" / "b" / "c" / "d" / "e", CHECKOUT_CONFIG)
        assert _found(tmp_path) == []

    def test_in_an_added_directory(self, tmp_path: Path) -> None:
        root, extra = tmp_path / "checkout", tmp_path / "context"
        root.mkdir()
        _repo(extra / "vendor", CHECKOUT_CONFIG)
        assert _found(root, None, extra) == [("vendor/.git/config", HEADER)]

    def test_a_checkout_reached_only_through_a_symlink_is_not_followed(self, tmp_path: Path) -> None:
        # Claude Code refuses reads outside the working directory through a symlink.
        outside = tmp_path / "outside"
        _repo(outside, CHECKOUT_CONFIG)
        root = tmp_path / "checkout"
        root.mkdir()
        (root / "link").symlink_to(outside, target_is_directory=True)
        assert _found(root) == []

    def test_a_symlink_loop_ends(self, tmp_path: Path) -> None:
        (tmp_path / "a").mkdir()
        (tmp_path / "a" / "loop").symlink_to(tmp_path, target_is_directory=True)
        assert _found(tmp_path) == []

    def test_git_directories_are_not_searched(self, tmp_path: Path) -> None:
        git = _repo(tmp_path)
        _repo(git / "inner", CHECKOUT_CONFIG)
        assert _found(tmp_path) == []

    def test_too_many_directories_to_search_refuses(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(credentials, "_MAX_SEARCHED_DIRS", 5)
        for n in range(10):
            (tmp_path / f"d{n}").mkdir()
        assert _found(tmp_path) == [(".", credentials.TOO_MANY_DIRS)]

    def test_as_many_directories_as_the_cap_is_fine(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(credentials, "_MAX_SEARCHED_DIRS", 5)
        for n in range(4):
            (tmp_path / f"d{n}").mkdir()
        assert _found(tmp_path) == []


class TestCredentialFiles:
    def test_google_auth_file_at_the_top(self, tmp_path: Path) -> None:
        (tmp_path / "gha-creds-0123abcd.json").write_text("{}", encoding="utf-8")
        (tmp_path / "sub").mkdir()
        (tmp_path / "sub" / "gha-creds-x.json").write_text("{}", encoding="utf-8")
        assert _found(tmp_path) == [("gha-creds-0123abcd.json", "a google-github-actions/auth credentials file")]

    @pytest.mark.parametrize("name", CREDENTIAL_FILE_VARS)
    def test_a_variable_naming_a_file_inside(self, tmp_path: Path, name: str) -> None:
        (tmp_path / "keys").mkdir()
        key = tmp_path / "keys" / "key.json"
        key.write_text("{}", encoding="utf-8")
        assert _found(tmp_path, {name: str(key)}) == [("keys/key.json", f"the file {name} names")]

    def test_a_variable_naming_a_file_outside(self, tmp_path: Path) -> None:
        key = tmp_path / "key.json"
        key.write_text("{}", encoding="utf-8")
        root = tmp_path / "checkout"
        root.mkdir()
        assert _found(root, {"GOOGLE_APPLICATION_CREDENTIALS": str(key)}) == []

    def test_a_variable_naming_a_missing_file(self, tmp_path: Path) -> None:
        assert _found(tmp_path, {"AWS_SHARED_CREDENTIALS_FILE": str(tmp_path / "missing")}) == []

    def test_a_dotdot_path_is_resolved(self, tmp_path: Path) -> None:
        root = tmp_path / "checkout"
        root.mkdir()
        key = tmp_path / "key.json"
        key.write_text("{}", encoding="utf-8")
        sneaky = f"{root}/../key.json"
        assert _found(root, {"GOOGLE_APPLICATION_CREDENTIALS": sneaky}) == []
        inside = f"{root}/sub/../creds.json"
        (root / "creds.json").write_text("{}", encoding="utf-8")
        assert _found(root, {"GOOGLE_APPLICATION_CREDENTIALS": inside}) == [
            ("creds.json", "the file GOOGLE_APPLICATION_CREDENTIALS names"),
        ]

    def test_added_directories_count(self, tmp_path: Path) -> None:
        root, extra = tmp_path / "checkout", tmp_path / "context"
        root.mkdir()
        _repo(extra, CHECKOUT_CONFIG)
        key = extra / "key.json"
        key.write_text("{}", encoding="utf-8")
        found = _found(root, {"GOOGLE_GHA_CREDS_PATH": str(key)}, extra)
        assert found == [(".git/config", HEADER), ("key.json", "the file GOOGLE_GHA_CREDS_PATH names")]

    def test_reads_the_process_environment_by_default(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        key = tmp_path / "key.json"
        key.write_text("{}", encoding="utf-8")
        monkeypatch.setenv("AWS_WEB_IDENTITY_TOKEN_FILE", str(key))
        assert [e.where for e in find_exposed_credentials([tmp_path])] == ["key.json"]


class TestNoSecretComesBack:
    def test_only_paths_and_fixed_descriptions(self, tmp_path: Path) -> None:
        _repo(tmp_path, CHECKOUT_CONFIG + '[remote "x"]\n\turl = https://u:hunter2@github.com/o/r\n')
        found = find_exposed_credentials([tmp_path], {})
        assert len(found) == 2
        text = " ".join(str(e) for e in found)
        assert TOKEN not in text and "hunter2" not in text

    def test_each_exposure_once(self, tmp_path: Path) -> None:
        _repo(tmp_path, CHECKOUT_CONFIG)
        assert len(find_exposed_credentials([tmp_path, tmp_path], {})) == 1

    def test_str(self) -> None:
        assert str(Exposure("x", ".git/config")) == ".git/config: x"
