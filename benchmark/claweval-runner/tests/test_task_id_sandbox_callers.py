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

"""Sandbox callers must pass Docker-safe run IDs for valid non-ASCII task IDs."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest

from ce_runner import batch_runner, sandbox, sandbox_helpers

REPO_ROOT = Path(__file__).resolve().parents[1]
TASK_ID = "T001 任务"


def _install_fake_claw_eval(monkeypatch, task_def, runner_cls) -> None:
    names = ("claw_eval", "claw_eval.config", "claw_eval.models",
             "claw_eval.models.task", "claw_eval.runner",
             "claw_eval.runner.sandbox_runner")
    for name in names:
        monkeypatch.setitem(sys.modules, name, ModuleType(name))
    sys.modules["claw_eval.config"].SandboxConfig = lambda image: SimpleNamespace(image=image)
    sys.modules["claw_eval.models.task"].TaskDefinition = SimpleNamespace(from_yaml=lambda _p: task_def)
    sys.modules["claw_eval.runner.sandbox_runner"].SandboxRunner = runner_cls


def _load_script(monkeypatch, filename: str):
    spec = importlib.util.spec_from_file_location(f"test_{filename}", REPO_ROOT / "scripts" / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


def _fake_runner(run_ids: list[str]):
    class Runner:
        def __init__(self, _cfg):
            pass
        def start_container(self, run_id: str):
            sandbox_helpers._validate_run_id(run_id)
            run_ids.append(run_id)
            return SimpleNamespace(sandbox_url="http://127.0.0.1:19999", run_id=run_id)
        def inject_files(self, *_args, **_kwargs):
            return 0
        def inject_grader_files(self, *_args, **_kwargs):
            return 0
        def stop_container(self, _handle):
            return True

    return Runner


def test_sandbox_execute_task_passes_safe_run_id(tmp_path, monkeypatch):
    task_dir = tmp_path / "task"
    task_yaml = task_dir / "task.yaml"
    task_dir.mkdir()
    task_yaml.write_text(f"task_id: {TASK_ID}\nuser_agent: null\n", encoding="utf-8")
    trace_dir = tmp_path / "traces"
    trace_dir.mkdir()
    session = tmp_path / "session.jsonl"
    session.write_text("{}\n", encoding="utf-8")
    task_def = SimpleNamespace(
        task_id=TASK_ID, sandbox_files=[], sandbox_grader_files=[], local_grader_files=[]
    )
    run_ids: list[str] = []
    _install_fake_claw_eval(monkeypatch, task_def, _fake_runner(run_ids))
    for name, value in (
        ("configure_tools", lambda *_a, **_kw: ("agent", None, None)),
        ("cleanup_mock_services", lambda: None),
        ("kill_mcp_bridges", lambda *_a, **_kw: None),
        ("reset_services", lambda *_a, **_kw: None),
        ("start_mock_services", lambda *_a, **_kw: None),
        ("restart_gateway", lambda *_a, **_kw: True),
    ):
        monkeypatch.setattr(f"ce_runner.infra.{name}", value)
    monkeypatch.setattr(sandbox, "run_agent", lambda *_a, **_kw: str(session))
    monkeypatch.setattr(sandbox, "collect_env_snapshot", lambda *_a, **_kw: {})
    monkeypatch.setattr(sandbox, "save_env_snapshot", lambda *_a, **_kw: None)
    result = sandbox.execute_task_sandbox(str(task_yaml), str(task_dir), str(trace_dir), {})
    assert result.get("error") is None and result["session_file"]
    assert len(run_ids) == 1 and sandbox_helpers._RUN_ID_RE.fullmatch(run_ids[0])


def test_batch_runner_starts_container_with_safe_run_id(tmp_path, monkeypatch):
    task_dir = tmp_path / "task"
    task_yaml = task_dir / "task.yaml"
    task_dir.mkdir()
    task_yaml.write_text(f"task_id: {TASK_ID}\ntask_name: Demo\nservices: []\ntools: []\n", encoding="utf-8")
    trace_dir = tmp_path / "traces"
    trace_dir.mkdir()
    run_ids: list[str] = []
    handle = SimpleNamespace(run_id="unused", sandbox_url="unused")
    def start_container(image, run_id, host_port):
        sandbox_helpers._validate_run_id(run_id)
        run_ids.append(run_id)
        return handle
    monkeypatch.setattr(sandbox_helpers, "start_sandbox_container", start_container)
    monkeypatch.setattr(sandbox_helpers, "stop_sandbox_container", Mock())
    task_def = SimpleNamespace(sandbox_files=[], sandbox_grader_files=[], local_grader_files=[])
    slot = dict(task_id=TASK_ID, agent_id="fixture", port_offset=0, sandbox_host_port=19001,
                sandbox_runner=Mock(), task_def=task_def, sandbox_url="unused")
    monkeypatch.setattr(batch_runner, "make_trace_dir", lambda _: str(trace_dir))
    monkeypatch.setattr(batch_runner, "check_gateway", lambda _: 18789)
    monkeypatch.setattr(batch_runner, "_resolve_batch_openclaw_config", lambda: str(tmp_path / "openclaw.json"))
    monkeypatch.setattr(batch_runner, "restart_gateway", lambda *_: True)
    monkeypatch.setattr(batch_runner, "find_missing_fixtures", lambda _: {})
    monkeypatch.setattr(batch_runner, "setup_parallel_workers", lambda *a, **kw: {"task_slots": {str(task_yaml): slot}})
    monkeypatch.setattr(batch_runner, "start_mock_services_with_offset", Mock())
    monkeypatch.setattr(batch_runner, "reset_services_with_offset", Mock())
    monkeypatch.setattr("ce_runner._common._agent_sessions_dir", lambda _: str(tmp_path / "absent"))
    session = tmp_path / "session.jsonl"
    session.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(batch_runner, "run_agent", Mock(return_value=str(session)))
    monkeypatch.setattr(batch_runner, "collect_env_snapshot", lambda *_a: {})
    monkeypatch.setattr(batch_runner, "save_env_snapshot", lambda *_a: None)
    monkeypatch.setattr(batch_runner, "fetch_audit_data", lambda *_a, **_kw: {})
    monkeypatch.setattr(batch_runner, "convert_and_grade_sandbox", lambda *_a, **_kw: {
        "task_score": 1.0, "passed": True, "completion": 1.0, "robustness": 1.0,
        "communication": 1.0, "safety": 1.0, "error": None,
    })
    for name in ("require_valid_config", "ensure_user_session_persistent", "stop_gateway",
                 "cleanup_mock_services", "kill_mcp_bridges", "cleanup_parallel_workers",
                 "reap_orphan_agent_processes"):
        monkeypatch.setattr(batch_runner, name, Mock())
    monkeypatch.setattr(batch_runner.time, "sleep", lambda _: None)
    args = SimpleNamespace(
        tasks_dir=str(tmp_path), tag=None, parallel=1, config=None, timeout=60,
        trials=1, skip_preflight=True,
    )
    batch_runner.run_batch(
        args, lambda _: {"model": "judge", "base_url": "unused"},
        lambda _: {"model_id": "agent", "base_url": "unused"},
        lambda _: {}, lambda *a, **kw: [str(task_dir)],
    )
    results = json.loads((trace_dir / "batch_results.json").read_text(encoding="utf-8"))
    assert results[0]["task_id"] == TASK_ID
    assert results[0]["trials"][0]["error"] is None
    assert len(run_ids) == 1 and sandbox_helpers._RUN_ID_RE.fullmatch(run_ids[0])


def test_debug_task_passes_safe_run_id(tmp_path, monkeypatch):
    mod = _load_script(monkeypatch, "debug_task.py")
    task_dir = tmp_path / "task"
    task_yaml = task_dir / "task.yaml"
    task_dir.mkdir()
    task_yaml.write_text(f"task_id: {TASK_ID}\nprompt:\n  text: hi\n", encoding="utf-8")
    monkeypatch.setenv("OPENCLAW_CONFIG", str(tmp_path / "openclaw.json"))
    run_ids: list[str] = []
    _install_fake_claw_eval(monkeypatch, SimpleNamespace(task_id=TASK_ID, sandbox_files=[]), _fake_runner(run_ids))
    for name, value in (
        ("check_gateway", lambda _: 18789),
        ("configure_tools", lambda *_a, **_kw: ("agent", None, SimpleNamespace(sandbox_mcp_name=None))),
        ("cleanup_mock_services", lambda: None),
        ("start_mock_services", lambda *_a: None),
        ("reset_services", lambda *_a, **_kw: None),
        ("restart_gateway", lambda *_a: False),
        ("kill_mcp_bridges", lambda *_a: None),
        ("cleanup_config", lambda *_a, **_kw: None),
    ):
        monkeypatch.setattr(mod, name, value)
    with pytest.raises(SystemExit) as exc:
        mod.run_debug(SimpleNamespace(task=str(task_dir), config=None, sandbox_image=None))
    assert exc.value.code == 1
    assert len(run_ids) == 1 and sandbox_helpers._RUN_ID_RE.fullmatch(run_ids[0])


def test_prompt_task_passes_safe_run_id(tmp_path, monkeypatch):
    mod = _load_script(monkeypatch, "prompt_task.py")
    config = tmp_path / "openclaw.json"
    config.write_text(json.dumps({"gateway": {"port": 18789, "auth": {"token": "tok"}}}), encoding="utf-8")
    task_yaml = tmp_path / "task.yaml"
    task_yaml.write_text(f"task_id: {TASK_ID}\n", encoding="utf-8")
    run_ids: list[str] = []
    _install_fake_claw_eval(monkeypatch, SimpleNamespace(task_id=TASK_ID, sandbox_files=[]), _fake_runner(run_ids))
    ctx = SimpleNamespace()
    for name, value in (
        ("check_gateway", lambda _: 18789),
        ("configure_tools", lambda *_a, **_kw: ("agent", None, ctx)),
        ("cleanup_mock_services", lambda: None),
        ("start_mock_services", lambda *_a: None),
        ("reset_services", lambda *_a, **_kw: None),
        ("restart_gateway", lambda *_a: False),
        ("kill_mcp_bridges", lambda *_a: None),
        ("cleanup_config", lambda *_a, **_kw: None),
    ):
        monkeypatch.setattr(mod, name, value)
    monkeypatch.setattr(sys, "argv", ["prompt_task.py", str(task_yaml), "--config", str(config)])
    with pytest.raises(SystemExit) as exc:
        mod.main()
    assert exc.value.code == 1
    assert len(run_ids) == 1 and sandbox_helpers._RUN_ID_RE.fullmatch(run_ids[0])
