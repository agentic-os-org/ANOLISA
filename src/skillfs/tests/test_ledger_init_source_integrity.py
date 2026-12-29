"""Existing-source integrity tests for the SkillFS ledger seed."""

from __future__ import annotations

import contextlib
import importlib.util
import os
import stat
from pathlib import Path
from unittest import mock

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "container" / "ledger-init.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("ledger_init_integrity", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MOD = _load_module()


@contextlib.contextmanager
def _existing_source_ok(source: Path):
    original_stat = Path.stat

    def fake_stat(path_self: Path, **kwargs):
        if path_self == source:
            return mock.Mock(st_uid=1000, st_mode=stat.S_IFDIR | 0o700)
        return original_stat(path_self, **kwargs)

    with (
        mock.patch.object(MOD.os, "geteuid", create=True, return_value=1000),
        mock.patch.object(Path, "stat", fake_stat),
    ):
        yield


def _seed_bundle(tmp_path: Path) -> tuple[Path, Path]:
    package = tmp_path / "package"
    skill = package / "demo"
    (skill / "scripts").mkdir(parents=True)
    (skill / "SKILL.md").write_text("# Demo skill\n", encoding="utf-8")
    run_script = skill / "scripts" / "run.sh"
    run_script.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    run_script.chmod(0o755)
    source = tmp_path / "source"
    assert MOD.seed(package, source) == [source / "demo"]
    return package, source


def test_existing_source_tampered_file_is_rejected(tmp_path: Path) -> None:
    package, source = _seed_bundle(tmp_path)
    (source / "demo" / "SKILL.md").write_text("tampered\n", encoding="utf-8")
    with _existing_source_ok(source):
        with pytest.raises(ValueError, match="seed differs or is unrecognized"):
            MOD.seed(package, source)


def test_existing_source_missing_file_is_rejected(tmp_path: Path) -> None:
    package, source = _seed_bundle(tmp_path)
    (source / "demo" / "SKILL.md").unlink()
    with _existing_source_ok(source):
        with pytest.raises(ValueError, match="seed differs or is unrecognized"):
            MOD.seed(package, source)


def test_existing_source_extra_file_is_rejected(tmp_path: Path) -> None:
    package, source = _seed_bundle(tmp_path)
    (source / "demo" / "extra.txt").write_text("extra\n", encoding="utf-8")
    with _existing_source_ok(source):
        with pytest.raises(ValueError, match="seed differs or is unrecognized"):
            MOD.seed(package, source)


def test_existing_source_executable_change_is_rejected(tmp_path: Path) -> None:
    if os.name == "nt":
        pytest.skip("Windows does not preserve POSIX executable bits")
    package, source = _seed_bundle(tmp_path)
    (source / "demo" / "scripts" / "run.sh").chmod(0o644)
    with _existing_source_ok(source):
        with pytest.raises(ValueError, match="seed differs or is unrecognized"):
            MOD.seed(package, source)


def test_existing_source_symlink_is_rejected(tmp_path: Path) -> None:
    package, source = _seed_bundle(tmp_path)
    target = tmp_path / "outside.txt"
    target.write_text("outside\n", encoding="utf-8")
    link = source / "demo" / "link.txt"
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are unavailable")
    with _existing_source_ok(source):
        with pytest.raises(ValueError, match="seed differs or is unrecognized"):
            MOD.seed(package, source)
