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

"""Regression tests for debug_task MCP verification timeout and banner sessions path."""

from __future__ import annotations

import asyncio
import importlib.util
import shlex
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
DEBUG_TASK_SCRIPT = REPO_ROOT / "scripts" / "debug_task.py"


def _load_debug_task() -> ModuleType:
    spec = importlib.util.spec_from_file_location("debug_task_mcp_timeout_test", DEBUG_TASK_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _install_fake_mcp(monkeypatch: pytest.MonkeyPatch, *, hang_seconds: float = 0.0, tools: list[str] | None = None):
    mcp_pkg = ModuleType("mcp")
    mcp_pkg.__path__ = []
    client_pkg = ModuleType("mcp.client")
    client_pkg.__path__ = []
    stdio_mod = ModuleType("mcp.client.stdio")
    session_mod = ModuleType("mcp.client.session")

    class FakeParams:
        def __init__(self, command, args):
            self.command = command
            self.args = args

    @asynccontextmanager
    async def fake_stdio_client(_params):
        yield object(), object()

    class FakeSession:
        def __init__(self, _read, _write):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def initialize(self):
            if hang_seconds > 0:
                await asyncio.sleep(hang_seconds)

        async def list_tools(self):
            return SimpleNamespace(tools=[SimpleNamespace(name=t) for t in (tools or [])])

    stdio_mod.StdioServerParameters = FakeParams
    stdio_mod.stdio_client = fake_stdio_client
    session_mod.ClientSession = FakeSession

    for name, mod in (
        ("mcp", mcp_pkg),
        ("mcp.client", client_pkg),
        ("mcp.client.stdio", stdio_mod),
        ("mcp.client.session", session_mod),
    ):
        monkeypatch.setitem(sys.modules, name, mod)


@pytest.mark.parametrize("bad_timeout", [0, -1, True, False, float("nan"), float("inf"), "30"])
def test_verify_mcp_tools_rejects_invalid_timeout(tmp_path: Path, bad_timeout: object) -> None:
    mod = _load_debug_task()
    task_yaml = tmp_path / "task.yaml"
    task_yaml.write_text("task_id: T001\n", encoding="utf-8")
    with pytest.raises(ValueError, match="timeout must be a positive finite number"):
        mod.verify_mcp_tools(str(task_yaml), timeout=bad_timeout)  # type: ignore[arg-type]


def test_verify_mcp_tools_times_out_when_server_hangs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_debug_task()
    task_yaml = tmp_path / "task.yaml"
    task_yaml.write_text("task_id: T001\n", encoding="utf-8")
    logs: list[str] = []
    monkeypatch.setattr(mod, "log", logs.append)
    _install_fake_mcp(monkeypatch, hang_seconds=5.0)

    assert mod.verify_mcp_tools(str(task_yaml), timeout=0.05) is None
    assert any("timed out after 0.05s" in msg for msg in logs)


def test_verify_mcp_tools_returns_tools_within_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_debug_task()
    task_yaml = tmp_path / "task.yaml"
    task_yaml.write_text("task_id: T001\n", encoding="utf-8")
    _install_fake_mcp(monkeypatch, hang_seconds=0.0, tools=["read_email", "send_email"])

    assert mod.verify_mcp_tools(str(task_yaml), timeout=2.0) == ["read_email", "send_email"]


def test_debug_banner_quotes_overridden_sessions_dir_with_spaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load_debug_task()
    task_dir = tmp_path / "T004_banner"
    task_dir.mkdir()
    task_yaml = task_dir / "task.yaml"
    task_yaml.write_text("task_id: T004_banner\nprompt:\n  text: hi\n", encoding="utf-8")

    spaced_cfg = tmp_path / "my openclaw state" / "openclaw.json"
    spaced_cfg.parent.mkdir()
    spaced_cfg.write_text("{}", encoding="utf-8")
    monkeypatch.delenv("OPENCLAW_CONFIG", raising=False)
    monkeypatch.setattr(mod, "OPENCLAW_CONFIG", str(spaced_cfg))

    handle = SimpleNamespace(run_id="dbg-4", sandbox_url="http://127.0.0.1:19004")
    runner = SimpleNamespace(
        start_container=lambda run_id: handle,
        inject_files=lambda _h, _td, task_dir: 0,
        stop_container=lambda _h: True,
    )
    for mod_name, attrs in (
        ("claw_eval", {"__path__": []}),
        ("claw_eval.config", {"SandboxConfig": lambda image: SimpleNamespace(image=image)}),
        ("claw_eval.models", {"__path__": []}),
        (
            "claw_eval.models.task",
            {"TaskDefinition": SimpleNamespace(from_yaml=lambda _p: SimpleNamespace(sandbox_files=[]))},
        ),
        ("claw_eval.runner", {"__path__": []}),
        ("claw_eval.runner.sandbox_runner", {"SandboxRunner": lambda _c: runner}),
    ):
        stub = ModuleType(mod_name)
        stub.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, mod_name, stub)

    monkeypatch.setattr(mod, "check_gateway", lambda _cp: 18789)
    monkeypatch.setattr(
        mod,
        "configure_tools",
        lambda _ty, sandbox_url=None, config_path=None: (
            "claweval-t004_banner",
            None,
            SimpleNamespace(mcp_name="m", sandbox_mcp_name="s"),
        ),
    )
    monkeypatch.setattr(mod, "cleanup_mock_services", lambda: None)
    monkeypatch.setattr(mod, "start_mock_services", lambda _ty, _td: None)
    monkeypatch.setattr(mod, "reset_services", lambda _ty, after_start=False: None)
    monkeypatch.setattr(mod, "restart_gateway", lambda _cp, _p: True)
    monkeypatch.setattr(mod, "verify_mcp_tools", lambda _ty: [])
    monkeypatch.setattr(mod, "kill_mcp_bridges", lambda _ty: None)
    monkeypatch.setattr(mod, "cleanup_config", lambda context=None, config_path=None: None)
    monkeypatch.setattr(mod, "get_model_config", lambda _cfg: {"model_id": "m1"})
    monkeypatch.setattr(mod.signal, "signal", lambda _sig, _h: None)
    monkeypatch.setattr(mod.time, "sleep", lambda _s: (_ for _ in ()).throw(KeyboardInterrupt()))

    mod.run_debug(SimpleNamespace(task=str(task_dir), config=None, sandbox_image=None))
    out = capsys.readouterr().out
    expected_dir = str(spaced_cfg.parent / "agents" / "claweval-t004_banner" / "sessions")
    assert f"ls {shlex.quote(expected_dir)}" in out
