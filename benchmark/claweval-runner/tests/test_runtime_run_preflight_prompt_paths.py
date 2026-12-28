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

"""Offline cross-platform path validation tests for runtime, run_task, preflight, and prompt_task."""

from __future__ import annotations

import errno
import importlib.util
import json
import os
import stat
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from ce_runner import preflight, run_task
from ce_runner import runtime_paths as rp


class _OsProxy:
    """Override os.name/sep/altsep on a target module without breaking pathlib.Path."""

    def __init__(self, *, name: str, sep: str, altsep: str | None) -> None:
        self.name = name
        self.sep = sep
        self.altsep = altsep

    def __getattr__(self, item: str) -> Any:
        return getattr(os, item)


def _load_prompt_task(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Any, list[str]]:
    common: Any = ModuleType("ce_runner._common")
    default_cfg = tmp_path / "state" / "openclaw.json"
    default_cfg.parent.mkdir(parents=True)
    default_cfg.write_text(json.dumps({"gateway": {"port": 1234, "auth": {"token": "t"}}}), encoding="utf-8")
    common.OPENCLAW_CONFIG = str(default_cfg)
    common._REPO_DIR = tmp_path
    common.load_task_yaml = lambda p: {"task_id": Path(p).stem}
    logs: list[str] = []
    common.log = logs.append
    common._agent_sessions_dir = lambda _aid: str(tmp_path / "sessions")
    infra = ModuleType("ce_runner.infra")
    for name in ("configure_tools", "cleanup_mock_services", "kill_mcp_bridges", "reset_services",
                 "start_mock_services", "restart_gateway", "cleanup_config", "check_gateway"):
        setattr(infra, name, lambda *_a, **_kw: pytest.fail(f"{name} must not be called"))
    pkg = ModuleType("ce_runner")
    pkg.__path__ = [str(Path(__file__).parents[1] / "src/ce_runner")]
    monkeypatch.setitem(sys.modules, "ce_runner", pkg)
    monkeypatch.setitem(sys.modules, "ce_runner._common", common)
    monkeypatch.setitem(sys.modules, "ce_runner.infra", infra)
    monkeypatch.delenv("OPENCLAW_CONFIG", raising=False)
    spec = importlib.util.spec_from_file_location("prompt_task_paths_test", Path(__file__).parents[1] / "scripts/prompt_task.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod, logs


def test_runtime_paths_tilde_anchoring_posix_users_and_eloop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(rp, "os", _OsProxy(name="nt", sep="\\", altsep="/"))
    assert Path(rp.normalize_runtime_file_path("~alice/trace.jsonl", label="--session")) == tmp_path / "~alice" / "trace.jsonl"
    for key in ("USERPROFILE", "HOMEPATH", "HOMEDRIVE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(rp.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(rp.Path, "expanduser", lambda self: self)
    assert Path(rp.normalize_runtime_file_path("~/trace.jsonl", label="--session")) == tmp_path / "trace.jsonl"

    monkeypatch.setattr(rp, "os", _OsProxy(name="posix", sep="/", altsep=None))
    assert Path(rp.normalize_runtime_file_path("~\\trace.jsonl", label="--output")) == tmp_path / "~\\trace.jsonl"
    fake_pwd: Any = ModuleType("pwd")
    fake_pwd.getpwnam = lambda user: SimpleNamespace(pw_dir="/home/alice") if user == "alice" else (_ for _ in ()).throw(KeyError(user))
    monkeypatch.setitem(sys.modules, "pwd", fake_pwd)
    with pytest.raises(ValueError, match="home directory"):
        rp.normalize_runtime_file_path("~unknown/trace.jsonl", label="--session")
    with pytest.raises(ValueError, match="not a directory"):
        rp.normalize_runtime_file_path("~alice", label="--session")

    monkeypatch.setattr(rp, "os", os)
    loop_parent = tmp_path / "loop"
    target = loop_parent / "out.jsonl"
    real_lstat = os.lstat
    monkeypatch.setattr(rp.os, "lstat", lambda p: (_ for _ in ()).throw(FileNotFoundError()) if Path(p) == target else (SimpleNamespace(st_mode=stat.S_IFLNK) if Path(p) == loop_parent else real_lstat(p)))
    monkeypatch.setattr(rp.os, "stat", lambda p: (_ for _ in ()).throw(OSError(errno.ELOOP, "loop")) if Path(p) == loop_parent else os.stat(p))
    with pytest.raises(ValueError, match="Invalid --output"):
        rp.validate_runtime_file_path(target, label="--output", must_exist=False)


def test_run_task_resolve_discover_selectors_and_openclaw_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    task_file = tmp_path / "task.yaml"
    task_file.write_text("task_id: T001\n", encoding="utf-8")
    real_lstat = os.lstat
    for mode, stat_err, expected in (
        (stat.S_IFLNK, FileNotFoundError("dangling"), "broken symlink"),
        (stat.S_IFLNK, OSError(errno.ELOOP, "loop"), "invalid task path"),
        (stat.S_IFIFO, None, "regular file or directory"),
    ):
        monkeypatch.setattr(run_task.os, "lstat", lambda p, m=mode: SimpleNamespace(st_mode=m) if Path(p) == task_file else real_lstat(p))
        if stat_err is not None:
            monkeypatch.setattr(run_task.os, "stat", lambda p, e=stat_err: (_ for _ in ()).throw(e) if Path(p) == task_file else os.stat(p))
        with pytest.raises(SystemExit) as exc:
            run_task.resolve_task(str(task_file))
        assert exc.value.code == 1 and expected in capsys.readouterr().out
    monkeypatch.undo()
    with pytest.raises(SystemExit) as exc:
        run_task.resolve_task(f"{task_file}{os.sep}")
    assert exc.value.code == 1 and "not a directory" in capsys.readouterr().out

    with pytest.raises(SystemExit) as exc:
        run_task.discover_tasks(str(task_file))
    assert exc.value.code == 1 and "Invalid --tasks-dir" in capsys.readouterr().out
    for flag in ("--prefix", "--filter", "--tag", "--range", "--tasks-string"):
        monkeypatch.setattr(sys, "argv", ["ce-runner", "batch", flag, "T\x85"])
        with pytest.raises(SystemExit) as exc:
            run_task.main()
        assert exc.value.code == 2 and "control characters" in capsys.readouterr().err

    monkeypatch.setattr(run_task, "require_valid_config", lambda *_a, **_k: None)
    monkeypatch.setattr(run_task, "_resolve_config_path", lambda: (_ for _ in ()).throw(ValueError("OPENCLAW_CONFIG must not contain control characters")))
    monkeypatch.setattr(run_task, "make_trace_dir", lambda *_a, **_k: pytest.fail("must not create trace dir"))
    args = SimpleNamespace(task=str(task_file), timeout=30, config=None, sandbox_image=None, trace_prefix="openclaw")
    with pytest.raises(SystemExit) as exc:
        run_task.run_single(args)
    assert exc.value.code == 1 and "Invalid OpenClaw config path" in capsys.readouterr().out


def test_preflight_tasks_dir_and_fixture_control_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tasks = tmp_path / "tasks"
    tdir = tasks / "T001"
    tdir.mkdir(parents=True)
    (tdir / "task.yaml").write_text("task_id: T001\nsandbox_files:\n  - fixtures/missing.bin\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    assert preflight.find_missing_fixtures_in_tasks_dir("~/tasks") == {str(tdir / "task.yaml"): ["fixtures/missing.bin"]}
    assert preflight.find_missing_fixtures_in_tasks_dir(tmp_path / "absent_dir") == {}
    for bad in ("", "   ", "bad\x85dir", str(tdir / "task.yaml")):
        with pytest.raises(ValueError):
            preflight.find_missing_fixtures_in_tasks_dir(bad)
    assert preflight._resolve_fixture_path(tdir, "fixtures/bad\nname.txt", tasks) is None


def test_prompt_task_control_env_task_paths_and_sandbox_image(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mod, logs = _load_prompt_task(monkeypatch, tmp_path)
    monkeypatch.setenv("OPENCLAW_CONFIG", "\t\n")
    with pytest.raises(ValueError, match="control characters"):
        mod.resolve_openclaw_config_path()
    with pytest.raises(ValueError, match="control characters"):
        mod._resolve_sessions_dir("a1", None, tmp_path / "state" / "openclaw.json")
    monkeypatch.delenv("OPENCLAW_CONFIG", raising=False)

    tasks_dir = tmp_path / "claw-eval" / "tasks"
    good_dir = tasks_dir / "T001_demo"
    good_dir.mkdir(parents=True)
    (good_dir / "task.yaml").write_text("task_id: T001_demo\n", encoding="utf-8")
    outside = tmp_path / "claw-eval" / "outside"
    outside.mkdir(parents=True)
    (outside / "task.yaml").write_text("task_id: outside\n", encoding="utf-8")
    assert mod._resolve_prompt_task_yaml("T001_demo") == (str(good_dir / "task.yaml"), str(good_dir))

    monkeypatch.chdir(tmp_path)
    (tmp_path / "task.yaml").write_text("task_id: cwd_trap\n", encoding="utf-8")
    for bad_task in ("", "   ", "bad\x85task", "../outside"):
        with pytest.raises(ValueError):
            mod._resolve_prompt_task_yaml(bad_task)
    monkeypatch.setattr(sys, "argv", ["prompt_task.py", "T001_demo", "--sandbox-image", "bad image\n"])
    with pytest.raises(SystemExit) as exc:
        mod.main()
    assert exc.value.code == 1 and any("Invalid --sandbox-image" in m for m in logs)
