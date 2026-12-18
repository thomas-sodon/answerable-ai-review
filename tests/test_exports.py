"""Where the findings file, the SARIF file and the transcripts may be written (rule S6)."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from answerable.exports import (
    ExportPathError,
    ExportTargets,
    check_export_path,
    export_targets,
    open_private,
    write_export,
)
from answerable.settings import SPEC_BY_NAME, resolve, validate_export_path, values_from_file

NAMES = ("findings_file", "sarif_file", "debug_transcript_dir")


@pytest.fixture
def cwd(tmp_path: Path) -> Path:
    path = tmp_path / "checkout"
    path.mkdir()
    return path


@pytest.fixture
def out(tmp_path: Path) -> Path:
    path = tmp_path / "out"
    path.mkdir()
    return path


class TestSettings:
    @pytest.mark.parametrize("name", NAMES)
    def test_never_read_from_a_settings_file(self, name: str) -> None:
        spec = SPEC_BY_NAME[name]
        assert spec.file_ok is False and spec.default == ""
        ignored: list[str] = []
        assert values_from_file({name: "/tmp/x"}, ignored=ignored) == {}
        assert ignored == [f"{name} (only read from flags and the environment)"]

    @pytest.mark.parametrize("name", NAMES)
    def test_flags_and_environment_set_them(self, name: str) -> None:
        assert resolve([("cli", {name: "/tmp/x"})]).get_str(name) == "/tmp/x"

    @pytest.mark.parametrize("value", ["", "/tmp/x.json", "/a b/c"])
    def test_valid(self, value: str) -> None:
        assert validate_export_path(value) is None

    @pytest.mark.parametrize("value", ["x.json", "./x", "../x", "~/x", "/tmp/a\nb", "/" + "a" * 4096, "\x00"])
    def test_invalid(self, value: str) -> None:
        assert validate_export_path(value) is not None


class TestCheck:
    def test_a_path_outside_is_returned_resolved(self, cwd: Path, out: Path) -> None:
        assert check_export_path(str(out / "f.json"), name="findings_file", cwd=cwd) == out.resolve() / "f.json"

    def test_a_relative_path_is_refused(self, cwd: Path) -> None:
        with pytest.raises(ExportPathError, match="findings-file is not an absolute path"):
            check_export_path("f.json", name="findings_file", cwd=cwd)

    @pytest.mark.parametrize("relative", ["", "f.json", "sub/f.json", "sub/../f.json"])
    def test_inside_the_working_directory_is_refused(self, cwd: Path, relative: str) -> None:
        with pytest.raises(ExportPathError, match="leads into the working directory"):
            check_export_path(str(cwd / relative), name="sarif_file", cwd=cwd)

    def test_dot_dot_out_of_the_working_directory_is_allowed(self, cwd: Path, out: Path) -> None:
        path = check_export_path(str(cwd / ".." / "out" / "f.json"), name="sarif_file", cwd=cwd)
        assert path == out.resolve() / "f.json"

    def test_a_symlink_into_the_working_directory_is_refused(self, cwd: Path, out: Path) -> None:
        (out / "link").symlink_to(cwd)
        with pytest.raises(ExportPathError, match="leads into the working directory"):
            check_export_path(str(out / "link" / "f.json"), name="findings_file", cwd=cwd)

    def test_a_final_symlink_into_the_working_directory_is_refused(self, cwd: Path, out: Path) -> None:
        (out / "f.json").symlink_to(cwd / "planted.json")
        with pytest.raises(ExportPathError, match="leads into the working directory"):
            check_export_path(str(out / "f.json"), name="findings_file", cwd=cwd)

    def test_a_working_directory_reached_through_a_symlink_is_refused(self, tmp_path: Path, out: Path) -> None:
        real = tmp_path / "real"
        real.mkdir()
        cwd = tmp_path / "cwd-link"
        cwd.symlink_to(real)
        with pytest.raises(ExportPathError):
            check_export_path(str(real / "f.json"), name="findings_file", cwd=cwd)
        with pytest.raises(ExportPathError):
            check_export_path(str(cwd / "f.json"), name="findings_file", cwd=cwd)

    def test_inside_a_context_directory_is_refused(self, cwd: Path, out: Path) -> None:
        with pytest.raises(ExportPathError, match="a context directory"):
            check_export_path(str(out / "f.json"), name="findings_file", cwd=cwd, readable=[out])
        link = cwd.parent / "ctx-link"
        link.symlink_to(out)
        with pytest.raises(ExportPathError):
            check_export_path(str(out / "t"), name="debug_transcript_dir", cwd=cwd, readable=[link],
                              directory=True)

    def test_a_directory_where_a_file_goes_is_refused(self, cwd: Path, out: Path) -> None:
        with pytest.raises(ExportPathError, match="not a regular file"):
            check_export_path(str(out), name="findings_file", cwd=cwd)

    def test_a_file_where_the_transcripts_go_is_refused(self, cwd: Path, out: Path) -> None:
        (out / "f").write_text("")
        with pytest.raises(ExportPathError, match="not a directory"):
            check_export_path(str(out / "f"), name="debug_transcript_dir", cwd=cwd, directory=True)
        assert check_export_path(str(out), name="debug_transcript_dir", cwd=cwd, directory=True) == out.resolve()

    @pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs mkfifo")
    def test_a_fifo_is_refused(self, cwd: Path, out: Path) -> None:
        os.mkfifo(out / "fifo")
        with pytest.raises(ExportPathError, match="not a regular file"):
            check_export_path(str(out / "fifo"), name="sarif_file", cwd=cwd)


class TestTargets:
    def test_none_by_default(self, cwd: Path) -> None:
        targets = export_targets(resolve([]), cwd=cwd)
        assert targets == ExportTargets(cwd=cwd)
        assert not targets.any and not targets.wants_findings

    def test_all_three(self, cwd: Path, out: Path) -> None:
        settings = resolve([("cli", {
            "findings_file": str(out / "f.json"), "sarif_file": str(out / "s.sarif"),
            "debug_transcript_dir": str(out / "t"),
        })])
        targets = export_targets(settings, cwd=cwd)
        assert targets.findings_file == out.resolve() / "f.json"
        assert targets.sarif_file == out.resolve() / "s.sarif"
        assert targets.transcript_dir == out.resolve() / "t"
        assert targets.wants_findings and targets.any

    def test_the_transcripts_alone_want_no_findings(self, cwd: Path, out: Path) -> None:
        targets = export_targets(resolve([("cli", {"debug_transcript_dir": str(out)})]), cwd=cwd)
        assert targets.any and not targets.wants_findings

    def test_the_same_file_twice_is_refused(self, cwd: Path, out: Path) -> None:
        (out / "link.json").symlink_to(out / "f.json")
        settings = resolve([("cli", {"findings_file": str(out / "f.json"), "sarif_file": str(out / "link.json")})])
        with pytest.raises(ExportPathError, match="same file"):
            export_targets(settings, cwd=cwd)

    def test_the_run_record_is_refused(self, cwd: Path, out: Path) -> None:
        settings = resolve([("cli", {"sarif_file": str(out / "run.json")})])
        with pytest.raises(ExportPathError, match="run record"):
            export_targets(settings, cwd=cwd, reserved=[out / "run.json"])

    def test_the_first_bad_path_names_its_flag(self, cwd: Path, out: Path) -> None:
        settings = resolve([("cli", {"findings_file": str(out / "f.json"), "debug_transcript_dir": str(cwd)})])
        with pytest.raises(ExportPathError, match=r"^debug-transcript-dir leads into"):
            export_targets(settings, cwd=cwd)


class TestWrite:
    def test_writes_and_makes_the_directory(self, out: Path) -> None:
        path = out / "new" / "f.json"
        assert write_export(path, "{}\n", what="findings file") is True
        assert path.read_text() == "{}\n"
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700

    def test_overwrites_a_file(self, out: Path) -> None:
        path = out / "f.json"
        path.write_text("old and longer")
        assert write_export(path, "new", what="findings file")
        assert path.read_text() == "new"

    def test_never_follows_a_final_symlink(self, out: Path, caplog: pytest.LogCaptureFixture) -> None:
        target = out / "target"
        target.write_text("keep")
        (out / "f.json").symlink_to(target)
        assert write_export(out / "f.json", "x", what="findings file") is False
        assert target.read_text() == "keep"
        assert "Could not write the findings file" in caplog.text

    def test_a_failure_is_logged_not_raised(self, out: Path, caplog: pytest.LogCaptureFixture) -> None:
        (out / "dir").mkdir()
        assert write_export(out / "dir", "x", what="SARIF file") is False
        assert "Could not write the SARIF file" in caplog.text

    def test_exclusive_refuses_an_existing_file(self, out: Path) -> None:
        (out / "t").write_text("")
        with pytest.raises(FileExistsError):
            open_private(out / "t", exclusive=True)
        fd = open_private(out / "u", exclusive=True)
        os.close(fd)
        assert stat.S_IMODE((out / "u").stat().st_mode) == 0o600

    def test_targets_check_again_before_writing(self, cwd: Path, out: Path,
                                                caplog: pytest.LogCaptureFixture) -> None:
        settings = resolve([("cli", {"findings_file": str(out / "sub" / "f.json")})])
        targets = export_targets(settings, cwd=cwd)
        (out / "sub").symlink_to(cwd)  # made after the check, before the write
        assert targets.write("findings_file", "x") is None
        assert not (cwd / "f.json").exists()
        assert "The findings-file was not written" in caplog.text

    def test_targets_write_only_their_files(self, cwd: Path, out: Path) -> None:
        targets = export_targets(resolve([("cli", {"sarif_file": str(out / "s.sarif")})]), cwd=cwd)
        assert targets.write("findings_file", "x") is None
        assert targets.write("transcript_dir", "x") is None
        assert targets.write("cwd", "x") is None
        assert targets.write("sarif_file", "x") == out.resolve() / "s.sarif"
