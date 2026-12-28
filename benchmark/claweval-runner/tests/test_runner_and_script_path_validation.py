# Copyright 2026 Alibaba Cloud
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Offline regression tests for skill_generator, worker_paths, task_paths, and report_paths."""
from __future__ import annotations

import errno
import os
import stat
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
for entry in (str(ROOT / "src"), str(ROOT / "scripts")):
    if entry not in sys.path:
        sys.path.insert(0, entry)

import report_configuration  # noqa: E402
import report_paths  # noqa: E402
import task_paths  # noqa: E402
from ce_runner import skill_generator, worker_paths  # noqa: E402


def _fake_stat(mode: int) -> SimpleNamespace:
    return SimpleNamespace(st_mode=mode)


class _OsProxy:
    """Override os.name/sep/altsep on a target module without breaking pathlib.Path."""

    def __init__(self, *, name: str, sep: str, altsep: str | None) -> None:
        self.name = name
        self.sep = sep
        self.altsep = altsep

    def __getattr__(self, item: str) -> Any:
        return getattr(os, item)


def test_skill_generator_rejects_cc_before_blank_and_validates_config_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("OPENCLAW_CONFIG", raising=False)
    for bad in ("\t", "\n", "\r", "\x85", " \t "):
        with pytest.raises(ValueError, match="control characters"):
            skill_generator._expand_openclaw_path(bad, label="cfg")
        with pytest.raises(ValueError, match="control characters"):
            skill_generator.resolve_openclaw_dir(config_path=bad)
        monkeypatch.setenv("OPENCLAW_CONFIG", bad)
        with pytest.raises(ValueError, match="control characters"):
            skill_generator.resolve_openclaw_dir()
    monkeypatch.setenv("OPENCLAW_CONFIG", "   ")
    assert skill_generator.resolve_openclaw_dir() == tmp_path / ".openclaw"

    cfg_dir = tmp_path / "cfg_dir"
    cfg_dir.mkdir()
    for bad_cfg in (str(cfg_dir), f"{tmp_path / 'openclaw.json'}{os.sep}", ".", "..", f"{tmp_path}{os.sep}."):
        with pytest.raises(ValueError, match="directory"):
            skill_generator.resolve_openclaw_dir(config_path=bad_cfg)
        with pytest.raises(ValueError, match="directory"):
            skill_generator.cleanup_task_skill("T001", config_path=bad_cfg)

    broken, fifo = tmp_path / "broken.json", tmp_path / "pipe.json"
    monkeypatch.setattr(os, "lstat", lambda p: _fake_stat(stat.S_IFLNK) if Path(p) == broken else _fake_stat(stat.S_IFIFO))
    monkeypatch.setattr(os, "stat", lambda _p: (_ for _ in ()).throw(FileNotFoundError("broken")))
    with pytest.raises(ValueError, match="broken symlink"):
        skill_generator.resolve_openclaw_dir(config_path=broken)
    with pytest.raises(ValueError, match="regular file"):
        skill_generator.resolve_openclaw_dir(config_path=fifo)

    monkeypatch.delenv("USERPROFILE", raising=False)
    monkeypatch.setenv("HOMEPATH", "\\Users\\ok")
    monkeypatch.setenv("HOMEDRIVE", "C:\x85")
    monkeypatch.setattr(skill_generator, "os", _OsProxy(name="nt", sep="\\", altsep="/"))
    assert not skill_generator._has_available_home("~")


def test_worker_paths_rejects_tab_env_cc_before_blank_and_nonregular_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    for bad in ("\t", "\n", "\x85"):
        with pytest.raises(ValueError, match="control characters"):
            worker_paths.expand_worker_path(bad, label="cfg")
        monkeypatch.setenv("OPENCLAW_CONFIG", bad)
        with pytest.raises(ValueError, match="control characters"):
            worker_paths.resolve_openclaw_config_target()
    monkeypatch.setenv("OPENCLAW_CONFIG", "   ")
    assert worker_paths.resolve_openclaw_config_target() == tmp_path / ".openclaw" / "openclaw.json"

    fifo = tmp_path / "cfg.fifo"
    monkeypatch.setattr(os, "lstat", lambda _p: _fake_stat(stat.S_IFIFO))
    with pytest.raises(ValueError, match="regular file"):
        worker_paths.validate_file_path(fifo, label="config_path", must_exist=False)

    monkeypatch.setattr(worker_paths, "os", _OsProxy(name="nt", sep="\\", altsep="/"))
    monkeypatch.setattr(os, "lstat", lambda _p: (_ for _ in ()).throw(FileNotFoundError()))
    assert worker_paths.validate_file_path("~otheruser", label="cfg") == tmp_path / "~otheruser"


def test_windows_tilde_user_and_posix_tilde_backslash_anchoring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))

    nt_os = _OsProxy(name="nt", sep="\\", altsep="/")
    for mod in (skill_generator, worker_paths, task_paths, report_paths):
        monkeypatch.setattr(mod, "os", nt_os)
    assert not task_paths.has_available_home("~other/tasks")
    assert not skill_generator._has_available_home("~other/openclaw.json")
    assert task_paths.expand_script_path("~other/tasks", label="--tasks-dir") == tmp_path / "~other" / "tasks"
    assert skill_generator._expand_openclaw_path("~other/openclaw.json", label="cfg") == tmp_path / "~other" / "openclaw.json"
    cfg = tmp_path / "cfg" / "config.yaml"
    cfg.parent.mkdir()
    cfg.write_text("defaults:\n  trace_dir: '~other/traces'\n", encoding="utf-8")
    resolved = report_configuration.resolve_report_configuration(str(cfg), repository_dir=tmp_path)
    assert Path(resolved["trace_dir"]) == cfg.parent / "~other" / "traces"

    posix_os = _OsProxy(name="posix", sep="/", altsep=None)
    for mod in (skill_generator, worker_paths, task_paths, report_paths):
        monkeypatch.setattr(mod, "os", posix_os)
    for fn, raw in (
        (lambda r: skill_generator._expand_openclaw_path(r, label="cfg"), r"~\openclaw.json"),
        (lambda r: worker_paths.expand_worker_path(r, label="cfg"), r"~\openclaw.json"),
        (lambda r: task_paths.expand_script_path(r, label="--tasks-dir"), r"~\tasks"),
        (lambda r: report_paths.expand_report_path(r, flag="--input"), r"~\batch.json"),
    ):
        assert fn(raw) == tmp_path / raw


def test_task_and_report_paths_reject_broken_symlinks_nonregular_dirs_and_eloop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for bad in (".", "..", "~", f"{tmp_path}{os.sep}.", f"{tmp_path}{os.sep}.."):
        with pytest.raises(IsADirectoryError):
            report_paths.validate_file_target(tmp_path / "x", flag="--output", raw=bad)

    broken, fifo, loop = tmp_path / "broken", tmp_path / "pipe", tmp_path / "loop"
    monkeypatch.setattr(
        os,
        "lstat",
        lambda p: _fake_stat(stat.S_IFIFO) if Path(p) == fifo else _fake_stat(stat.S_IFLNK),
    )

    def _fake_stat_follow(p: os.PathLike[str] | str) -> SimpleNamespace:
        if Path(p) == loop:
            raise OSError(errno.ELOOP, "Too many symbolic links")
        raise FileNotFoundError("broken")

    monkeypatch.setattr(os, "stat", _fake_stat_follow)
    with pytest.raises(FileNotFoundError, match="broken symlink"):
        task_paths.validate_file_target(broken, label="out", must_exist=False)
    with pytest.raises(FileNotFoundError, match="broken symlink"):
        report_paths.validate_file_target(broken, flag="--output")
    with pytest.raises(NotADirectoryError, match="broken symlink"):
        task_paths.validate_dir_target(broken, label="--tasks-dir", must_exist=False)
    with pytest.raises(NotADirectoryError, match="broken symlink"):
        report_paths.validate_dir_target(broken, flag="--output-dir")
    with pytest.raises(ValueError, match="regular file"):
        report_paths.validate_file_target(fifo, flag="--output")
    for fn in (
        lambda: task_paths.validate_file_target(loop, label="out", must_exist=False),
        lambda: task_paths.validate_dir_target(loop, label="--tasks-dir", must_exist=False),
        lambda: report_paths.validate_file_target(loop, flag="--output"),
        lambda: report_paths.validate_dir_target(loop, flag="--output-dir"),
    ):
        with pytest.raises(OSError) as exc:
            fn()
        assert exc.value.errno == errno.ELOOP
