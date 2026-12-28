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
"""Offline regression tests for grader_paths, comparison_paths, config_paths, and probe_paths."""
from __future__ import annotations

import errno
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

import comparison_paths  # noqa: E402
import config_paths  # noqa: E402
import probe_paths  # noqa: E402
from ce_runner import grader_paths  # noqa: E402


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


def test_control_chars_rejected_before_blank_checks_across_all_modules() -> None:
    for bad in ("\t", "\n", "\r", "\x85", " \t "):
        with pytest.raises(ValueError, match="control characters"):
            grader_paths.normalize_grader_file_path(bad, label="--trace")
        with pytest.raises(ValueError, match="control characters"):
            comparison_paths.expand_validated_path(bad, label="--csv")
        with pytest.raises(ValueError, match="control characters"):
            config_paths.expand_config_path(bad, label="--config")
        with pytest.raises(ValueError, match="control characters"):
            probe_paths.expand_config_path(bad, flag="--config")


def test_windows_tilde_user_homedrive_and_posix_tilde_backslash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))

    nt_os = _OsProxy(name="nt", sep="\\", altsep="/")
    for mod in (grader_paths, comparison_paths, config_paths, probe_paths):
        monkeypatch.setattr(mod, "os", nt_os)
    assert not grader_paths._has_available_home("~other/trace.jsonl")
    assert not comparison_paths._has_available_home("~other/out.csv")
    assert not config_paths.has_available_home("~other/openclaw.json")
    assert not probe_paths.has_available_home("~other/config.yaml")
    assert Path(grader_paths.normalize_grader_file_path("~other/trace.jsonl", label="--trace")) == (
        tmp_path / "~other" / "trace.jsonl"
    )
    assert comparison_paths.resolve_file_path("~other/out.csv", label="--csv") == tmp_path / "~other" / "out.csv"
    assert config_paths.expand_config_path("~other/openclaw.json", label="--config") == (
        tmp_path / "~other" / "openclaw.json"
    )
    assert probe_paths.expand_config_path("~other/config.yaml", flag="--config") == (
        tmp_path / "~other" / "config.yaml"
    )

    monkeypatch.delenv("USERPROFILE", raising=False)
    monkeypatch.setenv("HOMEPATH", "\\Users\\ok")
    monkeypatch.setenv("HOMEDRIVE", "C:\x85")
    assert not grader_paths._has_available_home("~")
    assert not probe_paths.has_available_home("~")

    posix_os = _OsProxy(name="posix", sep="/", altsep=None)
    for mod in (grader_paths, comparison_paths, config_paths, probe_paths):
        monkeypatch.setattr(mod, "os", posix_os)
    assert Path(grader_paths.normalize_grader_file_path(r"~\trace.jsonl", label="--trace")) == (
        tmp_path / r"~\trace.jsonl"
    )
    assert comparison_paths.resolve_file_path(r"~\out.csv", label="--csv") == tmp_path / r"~\out.csv"
    assert config_paths.expand_config_path(r"~\openclaw.json", label="--config") == tmp_path / r"~\openclaw.json"
    assert probe_paths.expand_config_path(r"~\config.yaml", flag="--config") == tmp_path / r"~\config.yaml"

    fake_pwd = ModuleType("pwd")
    fake_pwd.getpwnam = lambda user: (  # type: ignore[attr-defined]
        SimpleNamespace(pw_dir=str(tmp_path / "alice"))
        if user == "alice"
        else (_ for _ in ()).throw(KeyError(user))
    )
    monkeypatch.setitem(sys.modules, "pwd", fake_pwd)
    with pytest.raises(ValueError, match="home directory"):
        grader_paths.normalize_grader_file_path("~missing/trace.jsonl", label="--trace")
    with pytest.raises(ValueError, match="home directory"):
        probe_paths.expand_config_path("~missing/config.yaml", flag="--config")
    with pytest.raises(ValueError, match="not a directory"):
        grader_paths.normalize_grader_file_path("~alice", label="--trace")
    with pytest.raises(ValueError, match="not a directory"):
        comparison_paths.resolve_file_path("~alice", label="--csv")
    with pytest.raises(IsADirectoryError):
        config_paths.validate_file_target(tmp_path / "alice", raw="~alice", label="--config")
    with pytest.raises(IsADirectoryError):
        probe_paths.validate_config_target(tmp_path / "alice", raw="~alice")


def test_config_probe_grader_and_comparison_reject_dirs_broken_links_nonregular_and_eloop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for bad in (".", "..", "~", f"{tmp_path}{os.sep}.", f"{tmp_path}{os.sep}.."):
        with pytest.raises(IsADirectoryError):
            config_paths.validate_file_target(tmp_path / "x", raw=bad, label="--config")
        with pytest.raises(IsADirectoryError):
            probe_paths.validate_config_target(tmp_path / "x", raw=bad)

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
        config_paths.validate_file_target(broken, raw=str(broken), label="--config")
    with pytest.raises(ValueError, match="broken symlink"):
        config_paths.validate_dir_target(broken, label="--config-dir")
    with pytest.raises(FileNotFoundError, match="broken symlink"):
        probe_paths.validate_config_target(broken, raw=str(broken))
    with pytest.raises(ValueError, match="regular file"):
        config_paths.validate_file_target(fifo, raw=str(fifo), label="--config")
    with pytest.raises(ValueError, match="regular file"):
        probe_paths.validate_config_target(fifo, raw=str(fifo))

    for fn in (
        lambda: config_paths.validate_file_target(loop, raw=str(loop), label="--config"),
        lambda: config_paths.validate_dir_target(loop, label="--config-dir"),
        lambda: probe_paths.validate_config_target(loop, raw=str(loop)),
    ):
        with pytest.raises(OSError) as exc:
            fn()
        assert exc.value.errno == errno.ELOOP

    # Ancestor symlink loop propagation (not silently misreported as non-directory).
    def _fake_ancestor_lstat(p: os.PathLike[str] | str) -> SimpleNamespace:
        target = Path(p)
        if target == loop:
            return _fake_stat(stat.S_IFLNK)
        if target in loop.parents:
            return _fake_stat(stat.S_IFDIR)
        raise FileNotFoundError("missing")

    monkeypatch.setattr(os, "lstat", _fake_ancestor_lstat)
    with pytest.raises(ValueError, match="Too many symbolic links"):
        grader_paths.validate_grader_file_path(loop / "trace.jsonl", label="--trace", must_exist=False)
    with pytest.raises(ValueError, match="invalid ancestor"):
        comparison_paths.validate_parent_ancestors(loop / "out.csv", label="--csv")
    with pytest.raises(OSError) as exc:
        config_paths.validate_file_target(loop / "openclaw.json", label="--config")
    assert exc.value.errno == errno.ELOOP
    with pytest.raises(OSError) as exc:
        probe_paths.validate_config_target(loop / "config.yaml")
    assert exc.value.errno == errno.ELOOP
