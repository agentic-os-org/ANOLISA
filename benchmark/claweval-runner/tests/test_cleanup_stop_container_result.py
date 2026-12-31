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

"""A failed container stop must be visible in every cleanup path."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

RUNNER = Path(__file__).resolve().parents[1]


def _install_fake_claw_eval(monkeypatch: pytest.MonkeyPatch, runner_cls) -> None:
    for name in (
        "claw_eval",
        "claw_eval.config",
        "claw_eval.models",
        "claw_eval.models.task",
        "claw_eval.runner",
        "claw_eval.runner.sandbox_runner",
    ):
        monkeypatch.setitem(sys.modules, name, ModuleType(name))
    sys.modules["claw_eval.config"].SandboxConfig = lambda image: SimpleNamespace(image=image)
    sys.modules["claw_eval.models.task"].TaskDefinition = SimpleNamespace(
        from_yaml=lambda _path: SimpleNamespace(
            task_id="T_CLEAN", sandbox_files=[], sandbox_grader_files=[], local_grader_files=[]
        )
    )
    sys.modules["claw_eval.runner.sandbox_runner"].SandboxRunner = runner_cls


def test_tool_injector_logs_false_stop_container(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from ce_runner import tool_injector

    config = tmp_path / "openclaw.json"
    config.write_text(json.dumps({"mcp": None, "agents": None, "tools": None}), encoding="utf-8")
    logs: list[str] = []
    monkeypatch.setattr(tool_injector, "log", logs.append)

    class Runner:
        def __init__(self, result: object) -> None:
            self.result = result

        def stop_container(self, _handle: str) -> object:
            return self.result

    injector = tool_injector.ToolInjector(config)
    injector.cleanup_parallel(
        {
            "task_slots": {
                "a": {"task_id": "A", "agent_id": "claweval-a", "sandbox_handle": "h1", "sandbox_runner": Runner(False)},
                "b": {"task_id": "B", "agent_id": "claweval-b", "sandbox_handle": "h2", "sandbox_runner": Runner(True)},
            }
        },
        skip_dirs=True,
    )
    assert any("stop_container failed for A" in message for message in logs)
    assert not any("stop_container failed for B" in message for message in logs)


def test_sandbox_teardown_warns_on_false_stop_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ce_runner import infra, sandbox

    task = tmp_path / "task.yaml"
    task.write_text("task_id: T_CLEAN\nuser_agent: null\n", encoding="utf-8")
    runner = Mock()
    runner.start_container.return_value = SimpleNamespace(
        sandbox_url="http://127.0.0.1:9998", run_id="clean"
    )
    runner.inject_files.return_value = 0
    runner.stop_container.return_value = False
    _install_fake_claw_eval(monkeypatch, Mock(return_value=runner))
    logs: list[str] = []
    monkeypatch.setattr(sandbox, "log", logs.append)
    monkeypatch.setattr(infra, "configure_tools", Mock(return_value=("agent", None, None)))
    monkeypatch.setattr(infra, "cleanup_mock_services", Mock())
    monkeypatch.setattr(infra, "kill_mcp_bridges", Mock())
    monkeypatch.setattr(infra, "restart_gateway", Mock(return_value=False))
    monkeypatch.setattr(httpx, "post", lambda *_a, **_kw: httpx.Response(204))

    sandbox.execute_task_sandbox(str(task), str(tmp_path), str(tmp_path), {})

    assert any("stop_container failed during teardown" in message for message in logs)


def test_prompt_task_warns_on_false_stop_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    common = ModuleType("ce_runner._common")
    config = tmp_path / "config.json"
    config.write_text(
        json.dumps({"gateway": {"port": 1234, "auth": {"token": "offline"}}}),
        encoding="utf-8",
    )
    logs: list[str] = []
    common.OPENCLAW_CONFIG = str(config)
    common._REPO_DIR = tmp_path
    common.load_task_yaml = lambda *_args: {"task_id": "T_CLEAN"}
    common.log = logs.append
    common._agent_sessions_dir = lambda _agent: str(tmp_path)
    infra = ModuleType("ce_runner.infra")
    infra.configure_tools = lambda *_a, **_kw: ("claweval-t_clean", None, SimpleNamespace(mcp_name="m"))
    infra.cleanup_mock_services = lambda: None
    infra.kill_mcp_bridges = lambda *_a: None
    infra.reset_services = lambda *_a, **_kw: None
    infra.start_mock_services = lambda *_a: None
    infra.restart_gateway = lambda *_a: True
    infra.cleanup_config = lambda **_kw: None
    infra.check_gateway = lambda *_a: 18789
    package = ModuleType("ce_runner")
    package.__path__ = [str(RUNNER / "src/ce_runner")]
    monkeypatch.setitem(sys.modules, "ce_runner", package)
    monkeypatch.setitem(sys.modules, "ce_runner._common", common)
    monkeypatch.setitem(sys.modules, "ce_runner.infra", infra)

    task_dir = tmp_path / "T_CLEAN"
    task_dir.mkdir()
    task_yaml = task_dir / "task.yaml"
    task_yaml.write_text("task_id: T_CLEAN\n", encoding="utf-8")
    handle = SimpleNamespace(run_id="p-clean", sandbox_url="http://127.0.0.1:19010")
    runner = SimpleNamespace(
        start_container=lambda *_args, **_kwargs: handle,
        inject_files=lambda *_args, **_kwargs: 0,
        stop_container=lambda _handle: False,
    )
    _install_fake_claw_eval(monkeypatch, lambda _cfg: runner)
    spec = importlib.util.spec_from_file_location("prompt_cleanup_test", RUNNER / "scripts/prompt_task.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "_send_prompt", lambda *_a, **_kw: "session.jsonl")
    monkeypatch.setattr(module, "_parse_assistant_response", lambda _path: "hello")
    monkeypatch.setattr(sys, "argv", ["prompt_task.py", str(task_yaml)])

    with pytest.raises(SystemExit) as exc:
        module.main()

    assert exc.value.code == 0, "\n".join(logs)
    assert any("stop_container: failed to stop container" in message for message in logs)
    assert "  Container: stopped" not in logs
