"""Validate the SkillFS raw package stage root before any writes."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform != "linux", reason="SkillFS raw packages target Linux only"
)

_COMPONENT = Path(__file__).resolve().parents[1]
_CONTRACT = _COMPONENT / "packaging" / "anolisa" / "raw" / "component.toml"


@pytest.fixture
def stage_fixture(tmp_path: Path):
    source = tmp_path / "source"
    shutil.copytree(_COMPONENT / "docs/skills", source / "docs/skills")
    for name in ("Cargo.toml", "LICENSE", "README.md", "Makefile"):
        shutil.copyfile(_COMPONENT / name, source / name)
    shutil.copytree(
        _COMPONENT / "packaging",
        source / "packaging",
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    version = tomllib.loads(_CONTRACT.read_text())["component"]["version"]
    (source / "packaging/raw/verify-release.py").write_text(
        f"#!/usr/bin/env python3\nprint({version!r})\n", encoding="utf-8"
    )
    (source / "packaging/raw/verify-binaries.py").write_text(
        "#!/usr/bin/env python3\nraise SystemExit(0)\n", encoding="utf-8"
    )
    binary = source / "target/release/skillfs"
    binary.parent.mkdir(parents=True)
    binary.write_text(f"#!/bin/sh\necho 'skillfs {version}'\n", encoding="utf-8")
    binary.chmod(0o755)
    metadata = binary.parent / "skillfs-build.toml"
    metadata.write_text(
        f'version = "{version}"\ntarget_os = "linux"\ntarget_arch = "x86_64"\n'
        f'[binaries]\nskillfs = "{hashlib.sha256(binary.read_bytes()).hexdigest()}"\n',
        encoding="utf-8",
    )
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_make = fake_bin / "make"
    fake_make.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        "destdir=''\n"
        "binary=''\n"
        "for arg in \"$@\"; do\n"
        "    case \"$arg\" in\n"
        "        DESTDIR=*) destdir=\"${arg#DESTDIR=}\" ;;\n"
        "        BINARY=*) binary=\"${arg#BINARY=}\" ;;\n"
        "    esac\n"
        "done\n"
        "install -d \"$destdir/bin\"\n"
        "cp \"$binary\" \"$destdir/bin/skillfs\"\n",
        encoding="utf-8",
    )
    fake_make.chmod(0o755)
    env = {
        **os.environ,
        "SKILLFS_SOURCE_DIR": source.as_posix(),
        "RAW_CONTRACT": _CONTRACT.as_posix(),
        "BIN_DIR": binary.parent.as_posix(),
        "TARGET_OS": "linux",
        "TARGET_ARCH": "x86_64",
        "SOURCE_DATE_EPOCH": "1700000000",
        "SKILLFS_BUILD_METADATA": metadata.as_posix(),
        "PATH": f"{fake_bin.as_posix()}{os.pathsep}{os.environ.get('PATH', '')}",
    }
    env.pop("AWPRJ", None)

    def run_pack(
        destdir: str,
        *,
        command: str = "stage",
        cwd: Path | None = None,
        bin_dir: str | None = None,
        output_dir: Path | None = None,
    ):
        overrides = {"DESTDIR": destdir}
        if bin_dir is not None:
            overrides["BIN_DIR"] = bin_dir
        if output_dir is not None:
            overrides["OUTPUT_DIR"] = output_dir.as_posix()
        return subprocess.run(
            ["bash", (source / "packaging/raw/package.sh").as_posix(), command],
            env={**env, **overrides},
            cwd=str(cwd) if cwd is not None else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

    return run_pack, tmp_path


def _make_directory_link(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation is unavailable")


def test_stage_accepts_valid_destdir(stage_fixture) -> None:
    run_pack, tmp_path = stage_fixture
    destination = tmp_path / "valid-stage"
    proc = run_pack(destination.as_posix())
    assert proc.returncode == 0, proc.stderr
    assert (destination / ".anolisa/component.toml").is_file()
    assert (destination / "bin/skillfs").is_file()


def test_stage_rejects_linked_destdir_before_writing(stage_fixture) -> None:
    run_pack, tmp_path = stage_fixture
    target = tmp_path / "outside"
    target.mkdir()
    link = tmp_path / "stage-link"
    _make_directory_link(link, target)
    proc = run_pack(str(link))
    assert proc.returncode != 0
    assert "DESTDIR must not be a symlink" in proc.stderr
    assert list(target.iterdir()) == []


def test_stage_rejects_linked_destdir_with_trailing_slash(stage_fixture) -> None:
    run_pack, tmp_path = stage_fixture
    target = tmp_path / "outside"
    target.mkdir()
    link = tmp_path / "stage-link"
    _make_directory_link(link, target)
    proc = run_pack(str(link) + "/")
    assert proc.returncode != 0
    assert "DESTDIR must not be a symlink" in proc.stderr
    assert list(target.iterdir()) == []


def test_stage_rejects_linked_ancestor_destdir_before_writing(stage_fixture) -> None:
    run_pack, tmp_path = stage_fixture
    target = tmp_path / "outside"
    target.mkdir()
    link = tmp_path / "parent-link"
    _make_directory_link(link, target)
    proc = run_pack(str(link / "stage"))
    assert proc.returncode != 0
    assert "ancestor must not be a symlink" in proc.stderr
    assert not (target / "stage").exists()


def test_stage_rejects_file_destdir_before_writing(stage_fixture) -> None:
    run_pack, tmp_path = stage_fixture
    destination = tmp_path / "destination-file"
    destination.write_text("keep", encoding="utf-8")
    proc = run_pack(str(destination))
    assert proc.returncode != 0
    assert "DESTDIR must be a directory" in proc.stderr
    assert destination.read_text(encoding="utf-8") == "keep"


def test_stage_rejects_file_ancestor(stage_fixture) -> None:
    run_pack, tmp_path = stage_fixture
    ancestor = tmp_path / "ancestor-file"
    ancestor.write_text("keep", encoding="utf-8")
    proc = run_pack(str(ancestor / "stage"))
    assert proc.returncode != 0
    assert "ancestor is not a directory" in proc.stderr
    assert ancestor.read_text(encoding="utf-8") == "keep"


def test_stage_rejects_relative_destdir(stage_fixture) -> None:
    run_pack, tmp_path = stage_fixture
    proc = run_pack(
        "relative-stage", cwd=tmp_path, bin_dir=str(tmp_path / "missing-bin")
    )
    assert proc.returncode != 0
    assert "absolute path" in proc.stderr
    assert not (tmp_path / "relative-stage").exists()


@pytest.mark.parametrize("destdir", ["/", "//", "///"])
def test_stage_rejects_root_destdir(stage_fixture, destdir: str) -> None:
    run_pack, tmp_path = stage_fixture
    proc = run_pack(destdir, bin_dir=str(tmp_path / "missing-bin"))
    assert proc.returncode != 0
    assert "filesystem root" in proc.stderr


@pytest.mark.parametrize("segment", ["..", "."])
def test_stage_rejects_dot_segment_destdir(stage_fixture, segment: str) -> None:
    run_pack, tmp_path = stage_fixture
    proc = run_pack(
        f"{tmp_path.as_posix()}/nested/{segment}/stage",
        bin_dir=str(tmp_path / "missing-bin"),
    )
    assert proc.returncode != 0
    assert "dot segments" in proc.stderr
    assert not (tmp_path / "stage").exists()
    assert not (tmp_path / "nested" / "stage").exists()


def test_stage_rejects_empty_destdir(stage_fixture) -> None:
    run_pack, tmp_path = stage_fixture
    proc = run_pack("", bin_dir=str(tmp_path / "missing-bin"))
    assert proc.returncode != 0
    assert "DESTDIR is required" in proc.stderr


def test_package_ignores_linked_destdir(stage_fixture) -> None:
    run_pack, tmp_path = stage_fixture
    target = tmp_path / "outside"
    target.mkdir()
    link = tmp_path / "stage-link"
    _make_directory_link(link, target)
    proc = run_pack(str(link), command="package", output_dir=tmp_path / "output")
    assert proc.returncode == 0, proc.stderr
    assert list(target.iterdir()) == []
    assert list((tmp_path / "output").glob("skillfs-*.tar.gz"))
