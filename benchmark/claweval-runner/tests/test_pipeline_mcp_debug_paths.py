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
"""Offline regression tests for pipeline, MCP bridge, and debug_task path validation."""
from __future__ import annotations

import importlib.util
import os
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

if importlib.util.find_spec("mcp") is None:
    _mcp_pkg = types.ModuleType("mcp")
    _mcp_types = types.ModuleType("mcp.types")
    setattr(_mcp_types, "ImageContent", object)
    setattr(_mcp_types, "TextContent", object)
    setattr(_mcp_pkg, "types", _mcp_types)
    sys.modules.setdefault("mcp", _mcp_pkg)
    sys.modules.setdefault("mcp.types", _mcp_types)

from ce_runner import mcp_mock_services, mcp_sandbox_tools, pipeline  # noqa: E402


def _load_debug_task():
    spec = importlib.util.spec_from_file_location("debug_task_path_mod", REPO_ROOT / "scripts" / "debug_task.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _clear_home(mp: pytest.MonkeyPatch) -> None:
    for key in ("HOME", "USERPROFILE", "HOMEPATH", "HOMEDRIVE"):
        mp.setenv(key, "   ")


def _try_broken_symlink(path: Path) -> Path | None:
    try:
        path.symlink_to(path.parent / "missing_target")
    except OSError:
        return None
    return path


def test_pipeline_convert_and_archive_validate_paths_before_side_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, existing_dir, blocker = tmp_path / "home", tmp_path / "adir", tmp_path / "blocker.txt"
    home.mkdir()
    existing_dir.mkdir()
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.chdir(tmp_path)

    src_session = home / "s.jsonl"
    src_session.write_text('{"type":"message"}\n', encoding="utf-8")
    spaced_dir = tmp_path / " spaced dir"
    spaced_dir.mkdir()
    spaced_session = spaced_dir / " session.jsonl"
    spaced_session.write_text('{"type":"message"}\n', encoding="utf-8")
    broken = _try_broken_symlink(tmp_path / "broken.jsonl")

    assert pipeline.archive_session_alongside_trace("", str(tmp_path / "t.jsonl")) == ""
    assert pipeline.archive_session_alongside_trace(str(tmp_path / "missing.jsonl"), str(tmp_path / "t.jsonl")) == ""
    assert not (tmp_path / "sessions").exists()

    archived = pipeline.archive_session_alongside_trace("~/s.jsonl", "./~/trace.jsonl")
    assert Path(archived) == tmp_path / "~" / "sessions" / "trace.session.jsonl"
    assert Path(archived).is_file()
    archived_sp = pipeline.archive_session_alongside_trace(str(spaced_session), str(spaced_dir / " out.jsonl"))
    assert Path(archived_sp) == spaced_dir / "sessions" / " out.session.jsonl"

    for bad in ("   ", "\t", "bad\x85.jsonl", str(existing_dir), f"{tmp_path / 'x.jsonl'}{os.sep}", str(blocker / "x.jsonl")):
        with pytest.raises(ValueError):
            pipeline.archive_session_alongside_trace(bad, str(tmp_path / "t.jsonl"))
        with pytest.raises(ValueError):
            pipeline.archive_session_alongside_trace(str(src_session), bad)
    if broken is not None:
        with pytest.raises(ValueError, match="broken symlink"):
            pipeline.archive_session_alongside_trace(str(broken), str(tmp_path / "t.jsonl"))
        with pytest.raises(ValueError, match="broken symlink"):
            pipeline.archive_session_alongside_trace(str(src_session), str(broken))

    seen_cmds: list[list[str]] = []
    def _fake_run(cmd: list[str], **_kw: object) -> SimpleNamespace:
        seen_cmds.append(list(cmd))
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr(pipeline.subprocess, "run", _fake_run)

    for bad in ("", "   ", "\t", "bad\x85.jsonl", str(existing_dir), f"{tmp_path / 'o.jsonl'}{os.sep}", str(blocker / "o.jsonl")):
        with pytest.raises(ValueError):
            pipeline.phase_convert(bad, str(tmp_path / "task.yaml"), str(tmp_path / "out.jsonl"))
        with pytest.raises(ValueError):
            pipeline.phase_convert(str(src_session), str(tmp_path / "task.yaml"), bad)
    for bad_audit in ("   ", "\t", "\x85", str(existing_dir), f"{tmp_path / 'a.json'}{os.sep}"):
        with pytest.raises(ValueError):
            pipeline.phase_convert(str(src_session), str(tmp_path / "task.yaml"), str(tmp_path / "out.jsonl"), audit_data_path=bad_audit)
    if broken is not None:
        with pytest.raises(ValueError, match="broken symlink"):
            pipeline.phase_convert(str(src_session), str(tmp_path / "task.yaml"), str(broken))
    assert seen_cmds == []

    pipeline.phase_convert("~/s.jsonl", "./~/task.yaml", "  spaced_out.jsonl  ", audit_data_path="")
    assert seen_cmds[0][seen_cmds[0].index("--session") + 1] == str(src_session)
    assert seen_cmds[0][seen_cmds[0].index("--task-yaml") + 1] == str(tmp_path / "~" / "task.yaml")
    assert seen_cmds[0][seen_cmds[0].index("--output") + 1] == "  spaced_out.jsonl  "
    assert "--audit-data" not in seen_cmds[0]

    _clear_home(monkeypatch)
    with pytest.raises(ValueError):
        pipeline.archive_session_alongside_trace("~/s.jsonl", str(tmp_path / "t.jsonl"))
    with pytest.raises(ValueError):
        pipeline.phase_convert("~/s.jsonl", str(tmp_path / "task.yaml"), str(tmp_path / "out.jsonl"))


def test_mcp_bridges_validate_task_yaml_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home, existing_dir, blocker = tmp_path / "home", tmp_path / "adir", tmp_path / "blocker.txt"
    home.mkdir()
    existing_dir.mkdir()
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.chdir(tmp_path)

    home_yaml = home / "tasks" / "T001" / "task.yaml"
    home_yaml.parent.mkdir(parents=True)
    home_yaml.write_text("task_id: T001_home\nservices: []\n", encoding="utf-8")
    lit_yaml = tmp_path / "~" / "tasks" / "T002" / "task.yaml"
    lit_yaml.parent.mkdir(parents=True)
    lit_yaml.write_text("task_id: T002_lit\nservices: []\n", encoding="utf-8")
    broken = _try_broken_symlink(tmp_path / "broken_task.yaml")

    assert mcp_mock_services.MockServiceManager("~/tasks/T001/task.yaml").task["task_id"] == "T001_home"
    assert mcp_mock_services.MockServiceManager("./~/tasks/T002/task.yaml").task["task_id"] == "T002_lit"
    assert mcp_sandbox_tools._resolve_sandbox_task_id(None) == "sandbox"
    assert mcp_sandbox_tools._resolve_sandbox_task_id(tmp_path / "missing.yaml") == "sandbox"
    assert mcp_sandbox_tools._resolve_sandbox_task_id("~/tasks/T001/task.yaml") == "T001_home"
    assert mcp_sandbox_tools._resolve_sandbox_task_id("./~/tasks/T002/task.yaml") == "T002_lit"

    for bad in ("", "   ", "\t", "bad\x85.yaml", str(existing_dir), f"{home_yaml}{os.sep}", str(blocker / "task.yaml")):
        with pytest.raises(ValueError):
            mcp_mock_services.MockServiceManager(bad)
        with pytest.raises(ValueError):
            mcp_sandbox_tools._resolve_sandbox_task_id(bad)
    if broken is not None:
        with pytest.raises(ValueError, match="broken symlink"):
            mcp_mock_services.MockServiceManager(broken)
        with pytest.raises(ValueError, match="broken symlink"):
            mcp_sandbox_tools._resolve_sandbox_task_id(broken)

    monkeypatch.setattr(sys, "argv", ["mcp_mock_services.py", "--task-yaml", "bad\x85.yaml"])
    with pytest.raises(SystemExit) as exc_mock:
        mcp_mock_services.main()
    assert exc_mock.value.code == 2

    monkeypatch.setattr(sys, "argv", ["mcp_sandbox_tools.py", "--sandbox-url", "http://127.0.0.1:8080", "--task-yaml", "   "])
    with pytest.raises(SystemExit) as exc_sb:
        mcp_sandbox_tools.main()
    assert exc_sb.value.code == 2

    _clear_home(monkeypatch)
    with pytest.raises(ValueError):
        mcp_mock_services.MockServiceManager("~/tasks/T001/task.yaml")
    with pytest.raises(ValueError):
        mcp_sandbox_tools._resolve_sandbox_task_id("~/tasks/T001/task.yaml")


def test_debug_task_validates_openclaw_config_and_verify_mcp_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_debug_task()
    home, existing_dir, blocker = tmp_path / "home", tmp_path / "adir", tmp_path / "blocker.txt"
    home.mkdir()
    existing_dir.mkdir()
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.chdir(tmp_path)

    monkeypatch.setenv("OPENCLAW_CONFIG", "   ")
    assert Path(mod._resolve_debug_openclaw_config()) == home / ".openclaw" / "openclaw.json"
    for bad_env in ("\t", " \x85 ", str(existing_dir), f"{tmp_path / 'oc.json'}{os.sep}", str(blocker / "oc.json")):
        monkeypatch.setenv("OPENCLAW_CONFIG", bad_env)
        with pytest.raises(ValueError):
            mod._resolve_debug_openclaw_config()
    monkeypatch.delenv("OPENCLAW_CONFIG", raising=False)

    monkeypatch.setattr(mod, "OPENCLAW_CONFIG", "./~/openclaw.json")
    assert Path(mod._resolve_debug_openclaw_config()) == tmp_path / "~" / "openclaw.json"
    for bad_ov in (None, "", "   ", "\t", "bad\x85.json", str(existing_dir), f"{tmp_path / 'oc.json'}{os.sep}"):
        monkeypatch.setattr(mod, "OPENCLAW_CONFIG", bad_ov)
        with pytest.raises(ValueError):
            mod._resolve_debug_openclaw_config()

    broken = _try_broken_symlink(tmp_path / "broken_oc.json")
    if broken is not None:
        monkeypatch.setattr(mod, "OPENCLAW_CONFIG", str(broken))
        with pytest.raises(ValueError, match="broken symlink"):
            mod._resolve_debug_openclaw_config()
        with pytest.raises(ValueError, match="broken symlink"):
            mod.verify_mcp_tools(str(broken))

    for bad_yaml in ("", "   ", "\t", "bad\x85.yaml", str(existing_dir), str(tmp_path / "missing.yaml")):
        with pytest.raises(ValueError):
            mod.verify_mcp_tools(bad_yaml)

    task_dir = tmp_path / "T001_dbg"
    task_dir.mkdir()
    (task_dir / "task.yaml").write_text("task_id: T001_dbg\n", encoding="utf-8")
    monkeypatch.setattr(mod, "OPENCLAW_CONFIG", mod._INITIAL_OPENCLAW_CONFIG)
    monkeypatch.setenv("OPENCLAW_CONFIG", " \x85 ")
    gateway_mock = MagicMock(side_effect=AssertionError("must not check gateway"))
    monkeypatch.setattr(mod, "check_gateway", gateway_mock)
    with pytest.raises(SystemExit) as exc:
        mod.run_debug(SimpleNamespace(task=str(task_dir), config=None, sandbox_image=None))
    assert exc.value.code == 1
    gateway_mock.assert_not_called()
