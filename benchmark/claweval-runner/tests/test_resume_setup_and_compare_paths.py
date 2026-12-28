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
"""Offline regression tests for batch_resume, setup_env, and run_task_compare paths."""
from __future__ import annotations

import errno
import importlib.util
import os
import stat
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
for entry in (str(ROOT / "src"), str(ROOT / "scripts")):
    if entry not in sys.path:
        sys.path.insert(0, entry)

import run_task_compare  # noqa: E402
import setup_env  # noqa: E402
from ce_runner import batch_resume  # noqa: E402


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


def test_control_chars_rejected_before_blank_checks_and_env_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    for bad in ("\t", "\n", "\r", "\x85", " \t "):
        with pytest.raises(ValueError, match="control characters"):
            batch_resume.normalize_resume_path(bad)
        with pytest.raises(ValueError, match="control characters"):
            batch_resume.validate_resume_args(bad, True)
        with pytest.raises(ValueError, match="control characters"):
            setup_env.resolve_openclaw_config_path(bad)
        with pytest.raises(ValueError, match="control characters"):
            run_task_compare._validate_file_path(bad, label="--config")
        monkeypatch.setenv("OPENCLAW_CONFIG", bad)
        with pytest.raises(ValueError, match="control characters"):
            setup_env.resolve_openclaw_config_path()

    # ASCII spaces in OPENCLAW_CONFIG still fall back to default ~/.openclaw/openclaw.json.
    monkeypatch.setenv("OPENCLAW_CONFIG", "   ")
    assert setup_env.resolve_openclaw_config_path() == tmp_path / ".openclaw" / "openclaw.json"


def test_windows_tilde_user_homedrive_and_posix_tilde_backslash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))

    nt_os = _OsProxy(name="nt", sep="\\", altsep="/")
    for mod in (batch_resume, setup_env, run_task_compare):
        monkeypatch.setattr(mod, "os", nt_os)
    assert not batch_resume._has_available_home("~other/run")
    assert not setup_env._has_available_home("~other/openclaw.json")
    assert not run_task_compare._has_available_home("~other/cfg.yaml")
    assert Path(batch_resume.normalize_resume_path("~other/run")) == tmp_path / "~other" / "run"
    assert setup_env.resolve_openclaw_config_path("~other/openclaw.json") == tmp_path / "~other" / "openclaw.json"
    assert Path(run_task_compare._validate_file_path("~other/cfg.yaml", label="--config")) == (
        tmp_path / "~other" / "cfg.yaml"
    )

    monkeypatch.delenv("USERPROFILE", raising=False)
    monkeypatch.setenv("HOMEPATH", "\\Users\\ok")
    monkeypatch.setenv("HOMEDRIVE", "C:\x85")
    assert not batch_resume._has_available_home("~")
    assert not setup_env._has_available_home("~")
    assert not run_task_compare._has_available_home("~")

    posix_os = _OsProxy(name="posix", sep="/", altsep=None)
    for mod in (batch_resume, setup_env, run_task_compare):
        monkeypatch.setattr(mod, "os", posix_os)
    assert Path(batch_resume.normalize_resume_path(r"~\run")) == tmp_path / r"~\run"
    assert setup_env.resolve_openclaw_config_path(r"~\openclaw.json") == tmp_path / r"~\openclaw.json"
    assert Path(run_task_compare._validate_file_path(r"~\cfg.yaml", label="--config")) == tmp_path / r"~\cfg.yaml"

    fake_pwd = ModuleType("pwd")
    fake_pwd.getpwnam = lambda user: (  # type: ignore[attr-defined]
        SimpleNamespace(pw_dir=str(tmp_path / "alice"))
        if user == "alice"
        else (_ for _ in ()).throw(KeyError(user))
    )
    monkeypatch.setitem(sys.modules, "pwd", fake_pwd)
    with pytest.raises(ValueError, match="home directory"):
        batch_resume.normalize_resume_path("~missing/run")
    with pytest.raises(ValueError, match="home directory"):
        setup_env.resolve_openclaw_config_path("~missing/openclaw.json")
    with pytest.raises(ValueError, match="home directory"):
        run_task_compare._validate_file_path("~missing/cfg.yaml", label="--config")
    with pytest.raises(ValueError, match="not a directory"):
        setup_env.resolve_openclaw_config_path("~alice")
    with pytest.raises(ValueError, match="not a directory"):
        run_task_compare._validate_file_path("~alice", label="--config")


def test_file_targets_reject_dirs_broken_links_nonregular_and_eloop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    for bad in (".", "..", "~", f"{tmp_path}{os.sep}.", f"{tmp_path}{os.sep}.."):
        with pytest.raises(ValueError, match="not a directory"):
            setup_env.resolve_openclaw_config_path(bad)
        with pytest.raises(ValueError, match="not a directory"):
            run_task_compare._validate_file_path(bad, label="--config")

    broken, fifo, loop = tmp_path / "broken", tmp_path / "pipe", tmp_path / "loop"
    real_lstat = os.lstat

    def _fake_lstat(p: os.PathLike[str] | str) -> Any:
        target = Path(p)
        if target == fifo:
            return _fake_stat(stat.S_IFIFO)
        if target in (broken, loop):
            return _fake_stat(stat.S_IFLNK)
        return real_lstat(p)

    def _fake_stat_follow(p: os.PathLike[str] | str) -> SimpleNamespace:
        if Path(p) == loop:
            raise OSError(errno.ELOOP, "Too many symbolic links")
        raise FileNotFoundError("broken")

    monkeypatch.setattr(os, "lstat", _fake_lstat)
    monkeypatch.setattr(os, "stat", _fake_stat_follow)
    with pytest.raises(ValueError, match="broken symlink"):
        setup_env.validate_openclaw_config_path(broken)
    with pytest.raises(ValueError, match="broken symlink"):
        run_task_compare._validate_file_path(broken, label="--config")
    with pytest.raises(ValueError, match="regular file"):
        setup_env.validate_openclaw_config_path(fifo)
    with pytest.raises(ValueError, match="regular file"):
        run_task_compare._validate_file_path(fifo, label="--config")
    with pytest.raises(ValueError, match="Too many symbolic links"):
        setup_env.validate_openclaw_config_path(loop)
    with pytest.raises(ValueError, match="Too many symbolic links"):
        run_task_compare._validate_file_path(loop, label="--config")
    with pytest.raises(ValueError, match="Too many symbolic links"):
        batch_resume.validate_resume_args(loop, False)

    # Ancestor symlink loops propagate cleanly instead of being hidden by Path.is_dir().
    with pytest.raises(ValueError, match="Too many symbolic links"):
        batch_resume.validate_resume_args(loop / "child", False)
    with pytest.raises(ValueError, match="Too many symbolic links"):
        setup_env.validate_openclaw_config_path(loop / "openclaw.json")
    with pytest.raises(ValueError, match="Too many symbolic links"):
        run_task_compare._validate_file_path(loop / "cfg.yaml", label="--config")


def test_setup_env_import_on_windows_with_only_home_uses_guarded_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "only-home"
    home.mkdir()
    for var in ("USERPROFILE", "HOMEPATH", "HOMEDRIVE", "OPENCLAW_CONFIG"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(home))

    def _raise_no_home(cls: type[Path]) -> Path:
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(Path, "home", classmethod(_raise_no_home))
    monkeypatch.setattr(os.path, "expanduser", lambda path: path)
    nt_os = _OsProxy(name="nt", sep="\\", altsep="/")
    monkeypatch.setitem(sys.modules, "os", nt_os)

    script = ROOT / "scripts" / "setup_env.py"
    spec = importlib.util.spec_from_file_location("setup_env_windows_home_only", script)
    assert spec is not None and spec.loader is not None
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)

    expected = home / ".openclaw" / "openclaw.json"
    assert loaded._resolve_home_dir() == home
    assert loaded._DEFAULT_OPENCLAW_CONFIG == expected
    assert loaded.OPENCLAW_CONFIG == expected
    assert loaded.resolve_openclaw_config_path() == expected
    assert loaded.parse_cli_args(["--help"]).help is True

    monkeypatch.setenv("HOME", "   ")
    assert loaded._resolve_home_dir() is None
    assert loaded._default_openclaw_config() is None
