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

"""Offline regression tests for shared path and identifier validation in _common."""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from ce_runner import _common  # noqa: E402


def _set_home(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("HOME", value)
    monkeypatch.setenv("USERPROFILE", value)
    monkeypatch.delenv("HOMEPATH", raising=False)
    monkeypatch.delenv("HOMEDRIVE", raising=False)


@pytest.mark.parametrize("bad", ["\t", "\n", "\r", "\x85", "a\nb", "a\x85b"])
def test_control_chars_rejected_before_blank_fallback_in_env_and_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad: str
) -> None:
    _set_home(monkeypatch, str(tmp_path))
    monkeypatch.setenv("OPENCLAW_CONFIG", bad)
    with pytest.raises(ValueError, match="control characters"):
        _common._default_openclaw_config()

    monkeypatch.setenv("OPENCLAW_SESSIONS_DIR", bad)
    with pytest.raises(ValueError, match="control characters"):
        _common._default_sessions_dir()

    with pytest.raises(ValueError, match="control characters"):
        _common.resolve_cli_path(bad, label="--config")

    with pytest.raises(ValueError, match="control characters"):
        _common.resolve_cli_path("a\x00b", label="--config")


def test_env_and_cli_paths_preserve_spaces_anchor_tilde_and_guard_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    _set_home(monkeypatch, str(tmp_path / "home"))

    assert _common.resolve_cli_path(" ~/cfg.yaml", label="--config") == " ~/cfg.yaml"
    anchored = _common.resolve_cli_path("./~/cfg.yaml", label="--config")
    assert anchored is not None and Path(anchored) == work / "~" / "cfg.yaml"
    monkeypatch.setenv("OPENCLAW_SESSIONS_DIR", "   ")
    assert Path(_common._default_sessions_dir()) == tmp_path / "home" / ".openclaw" / "agents" / "main" / "sessions"
    monkeypatch.setenv("OPENCLAW_SESSIONS_DIR", "~/sessions")
    assert Path(_common._default_sessions_dir()) == tmp_path / "home" / "sessions"

    _set_home(monkeypatch, "   ")
    with pytest.raises(ValueError, match="home directory is unavailable"):
        _common.resolve_cli_path("~/cfg.yaml", label="--config")
    monkeypatch.delenv("OPENCLAW_CONFIG", raising=False)
    with pytest.raises(ValueError, match="home directory is unavailable"):
        _common._default_openclaw_config()

    _set_home(monkeypatch, f"{tmp_path}\x85bad")
    with pytest.raises(ValueError, match="home directory is unavailable"):
        _common.resolve_cli_path("~/cfg.yaml", label="--config")

    if os.name == "nt":
        other = _common.resolve_cli_path("~other/cfg.yaml", label="--config")
        assert other is not None and Path(other) == work / "~other" / "cfg.yaml"


def test_atomic_write_config_guards_targets_and_anchors_relative_tilde(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "work"
    home = tmp_path / "home"
    work.mkdir()
    home.mkdir()
    monkeypatch.chdir(work)
    _set_home(monkeypatch, str(home))

    _common.atomic_write_config("./~/openclaw.json", {"ok": True})
    assert json.loads((work / "~" / "openclaw.json").read_text(encoding="utf-8")) == {"ok": True}
    assert not (home / "openclaw.json").exists()

    target_dir = tmp_path / "dir_cfg"
    target_dir.mkdir()
    with pytest.raises(ValueError, match="directory"):
        _common.atomic_write_config(target_dir, {"ok": True})
    assert not (tmp_path / "dir_cfg.last-good").exists()
    assert not (tmp_path / "dir_cfg.bak").exists()

    file_ancestor = tmp_path / "blocker"
    file_ancestor.write_text("x", encoding="utf-8")
    with pytest.raises(ValueError, match="non-directory ancestor"):
        _common.atomic_write_config(file_ancestor / "sub" / "openclaw.json", {"ok": True})

    with pytest.raises(ValueError, match="directory"):
        _common.atomic_write_config(f"{tmp_path / 'cfg'}{os.sep}", {"ok": True})

    nan_target = tmp_path / "nan_dir" / "openclaw.json"
    with pytest.raises(ValueError):
        _common.atomic_write_config(nan_target, {"ratio": float("nan")})
    assert not nan_target.parent.exists()


def test_broken_symlink_rejected_before_writes_or_loads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dangling_target = tmp_path / "missing_dir" / "real.json"
    broken = tmp_path / "broken.json"
    called: list[object] = []
    monkeypatch.setattr(_common.subprocess, "run", lambda *a, **kw: called.append(a))

    try:
        broken.symlink_to(dangling_target)
    except (OSError, NotImplementedError):
        real_lstat, real_stat = os.lstat, os.stat
        monkeypatch.setattr(
            _common.os,
            "lstat",
            lambda p: SimpleNamespace(st_mode=stat.S_IFLNK) if Path(p) == broken else real_lstat(p),
        )
        monkeypatch.setattr(
            _common.os,
            "stat",
            lambda p: (_ for _ in ()).throw(FileNotFoundError(p)) if Path(p) == broken else real_stat(p),
        )

    with pytest.raises(ValueError, match="broken symlink"):
        _common.atomic_write_config(broken, {"ok": True})
    assert not dangling_target.parent.exists()

    with pytest.raises(ValueError, match="broken symlink"):
        _common.load_config(broken)

    with pytest.raises(ValueError, match="broken symlink"):
        _common.init_config_defaults(broken)
    assert called == []


def test_init_config_defaults_and_id_validators_reject_invalid_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    called: list[object] = []
    monkeypatch.setattr(_common.subprocess, "run", lambda *a, **kw: called.append(a))
    for bad in ("", "   ", "\t", "a\x85b", str(tmp_path)):
        with pytest.raises(ValueError):
            _common.init_config_defaults(bad)
    assert called == []

    for bad_id in ("\t", "\nT001", "T001\x85x"):
        with pytest.raises(ValueError, match="control characters"):
            _common.validate_task_id(bad_id)
        with pytest.raises(ValueError, match="control characters"):
            _common.validate_task_dir_name(bad_id)
        with pytest.raises(ValueError, match="control characters"):
            _common.validate_trace_prefix(bad_id)
