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

"""Regression tests for prompt_task task_id and gateway config validation."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import httpx
import pytest


@pytest.fixture
def prompt_mod(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    common = ModuleType("ce_runner._common")
    default_cfg = tmp_path / "state" / "openclaw.json"
    default_cfg.parent.mkdir(parents=True)
    default_cfg.write_text(
        json.dumps({"gateway": {"port": 1234, "auth": {"token": "tok-ok"}}}),
        encoding="utf-8",
    )
    common.OPENCLAW_CONFIG = str(default_cfg)
    common._REPO_DIR = tmp_path
    common.load_task_yaml = lambda _p: {"task_id": "T001"}
    logs: list[str] = []
    common.log = logs.append
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    common._agent_sessions_dir = lambda _aid: str(sessions)

    infra = ModuleType("ce_runner.infra")
    for name in (
        "configure_tools",
        "cleanup_mock_services",
        "kill_mcp_bridges",
        "reset_services",
        "start_mock_services",
        "restart_gateway",
        "cleanup_config",
        "check_gateway",
    ):
        setattr(infra, name, lambda *_a, **_kw: pytest.fail(f"{name} must not be called"))

    pkg = ModuleType("ce_runner")
    pkg.__path__ = [str(Path(__file__).parents[1] / "src/ce_runner")]
    monkeypatch.setitem(sys.modules, "ce_runner", pkg)
    monkeypatch.setitem(sys.modules, "ce_runner._common", common)
    monkeypatch.setitem(sys.modules, "ce_runner.infra", infra)
    monkeypatch.delenv("OPENCLAW_CONFIG", raising=False)

    path = Path(__file__).parents[1] / "scripts/prompt_task.py"
    spec = importlib.util.spec_from_file_location("prompt_task_hardening_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, logs, tmp_path


@pytest.mark.parametrize(
    "bad_task_id",
    [
        "../escape",
        "nested/task",
        "nested\\task",
        ".hidden",
        " T001 ",
        "T001\nbad",
        "T001\x00bad",
        "C:T001",
        "",
        "   ",
        123,
    ],
)
def test_main_rejects_unsafe_task_id_before_gateway_check(
    prompt_mod, monkeypatch: pytest.MonkeyPatch, bad_task_id: object
) -> None:
    module, logs, tmp_path = prompt_mod
    task_file = tmp_path / "task.yaml"
    task_file.write_text("task_id: placeholder\n", encoding="utf-8")
    monkeypatch.setattr(module, "load_task_yaml", lambda _p: {"task_id": bad_task_id})
    monkeypatch.setattr(sys, "argv", ["prompt_task.py", str(task_file)])

    with pytest.raises(SystemExit) as exc:
        module.main()
    assert exc.value.code == 1
    assert any("Invalid task YAML" in msg for msg in logs)


@pytest.mark.parametrize(
    ("raw_content", "expected_fragment"),
    [
        ("{broken json", "cannot read OpenClaw config"),
        ("[]", "config root must be a JSON object"),
        (json.dumps({"gateway": []}), "gateway must be a JSON object"),
        (json.dumps({"gateway": {}}), "gateway.port"),
        (json.dumps({"gateway": {"port": True, "auth": {"token": "ok"}}}), "gateway.port"),
        (json.dumps({"gateway": {"port": 0, "auth": {"token": "ok"}}}), "gateway.port"),
        (json.dumps({"gateway": {"port": 70000, "auth": {"token": "ok"}}}), "gateway.port"),
        (json.dumps({"gateway": {"port": "18789", "auth": {"token": "ok"}}}), "gateway.port"),
        (json.dumps({"gateway": {"port": 18789, "auth": "bad"}}), "gateway.auth"),
        (json.dumps({"gateway": {"port": 18789, "auth": {}}}), "gateway.auth.token"),
        (json.dumps({"gateway": {"port": 18789, "auth": {"token": "   "}}}), "gateway.auth.token"),
        (
            json.dumps({"gateway": {"port": 18789, "auth": {"token": "sec\r\nX-Inject: 1"}}}),
            "gateway.auth.token",
        ),
        (
            json.dumps({"gateway": {"port": 18789, "auth": {"token": "tok with space"}}}),
            "gateway.auth.token",
        ),
    ],
)
def test_send_prompt_rejects_malformed_gateway_config_without_http_call(
    prompt_mod,
    monkeypatch: pytest.MonkeyPatch,
    raw_content: str,
    expected_fragment: str,
) -> None:
    module, logs, tmp_path = prompt_mod
    cfg = tmp_path / "bad_openclaw.json"
    cfg.write_text(raw_content, encoding="utf-8")
    monkeypatch.setattr(httpx, "post", lambda *_a, **_kw: pytest.fail("httpx.post must not be called"))

    assert module._send_prompt("ping", "agent", 30, config_path=cfg) == ""
    assert any(expected_fragment in msg for msg in logs)
    assert all("X-Inject" not in msg for msg in logs)


def test_send_prompt_rejects_deep_json_and_missing_config_and_bad_timeout(
    prompt_mod, monkeypatch: pytest.MonkeyPatch
) -> None:
    module, logs, tmp_path = prompt_mod
    monkeypatch.setattr(httpx, "post", lambda *_a, **_kw: pytest.fail("httpx.post must not be called"))

    missing = tmp_path / "does_not_exist.json"
    assert module._send_prompt("ping", "agent", 30, config_path=missing) == ""
    assert any("cannot read OpenClaw config" in msg for msg in logs)

    logs.clear()
    deep = tmp_path / "deep.json"
    deep.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(
        module.json,
        "load",
        lambda *_a, **_kw: (_ for _ in ()).throw(RecursionError("maximum recursion depth exceeded")),
    )
    assert module._send_prompt("ping", "agent", 30, config_path=deep) == ""
    assert any("cannot read OpenClaw config" in msg for msg in logs)

    logs.clear()
    for bad_timeout in (0, -5, True, float("nan")):
        assert module._send_prompt("ping", "agent", bad_timeout) == ""
    assert len(logs) == 4
