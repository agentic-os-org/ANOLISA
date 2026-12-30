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

"""Offline regression tests for ToolInjector.configure() deny-list isolation."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from ce_runner import tool_injector
from ce_runner.tool_injector import ToolInjector


def _write_config(path: Path, servers: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"agents": {"defaults": {"maxConcurrent": 4}, "list": []}, "mcp": {"servers": servers}}),
        encoding="utf-8",
    )


def _write_task(path: Path, task_id: str = "T100_iso") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"task_id: {task_id}\nservices:\n  - name: calendar\n    port: 5001\ntools:\n  - name: calendar_list\n",
        encoding="utf-8",
    )
    return path


def test_configure_derives_extra_deny_from_loaded_config_without_toctou_reread(tmp_path: Path) -> None:
    cfg = tmp_path / "openclaw.json"
    _write_config(
        cfg,
        {"external-alpha": {"command": "node"}, "ce-mock-T999": {"command": "python"}},
    )
    task = _write_task(tmp_path / "task.yaml", "T100_single_read")

    real_load = tool_injector._load_openclaw_config
    load_calls: list[str] = []

    def counting_load(config_path: str) -> dict:
        load_calls.append(config_path)
        return real_load(config_path)

    with (
        patch("ce_runner.tool_injector.subprocess.run"),
        patch("ce_runner.tool_injector.init_config_defaults"),
        patch("ce_runner.tool_injector._load_openclaw_config", side_effect=counting_load),
    ):
        ctx = ToolInjector(cfg).configure(str(task), port_offset=0, sandbox_url="http://localhost:20000")

    # Exactly 2 reads: pre-CLI validation + single post-defaults load (no separate _build_deny_list read).
    assert len(load_calls) == 2

    saved = json.loads(cfg.read_text(encoding="utf-8"))
    agent = next(a for a in saved["agents"]["list"] if a["id"] == ctx.agent_id)
    deny = agent["tools"]["deny"]
    assert "external-alpha__*" in deny
    assert "ce-mock-T999__*" in deny
    assert f"{ctx.mcp_name}__*" not in deny
    assert f"{ctx.sandbox_mcp_name}__*" not in deny


def test_configure_fails_closed_instead_of_silently_dropping_deny_list_on_read_error(
    tmp_path: Path,
) -> None:
    cfg = tmp_path / "openclaw.json"
    _write_config(cfg, {"secret-host-mcp": {"command": "node"}, "ce-mock-OTHER": {"command": "python"}})
    original = cfg.read_text(encoding="utf-8")
    task = _write_task(tmp_path / "task.yaml", "T101_fail_closed")

    real_load = tool_injector._load_openclaw_config
    call_count = {"n": 0}

    def transient_error_on_second_read(config_path: str) -> dict:
        call_count["n"] += 1
        if call_count["n"] == 2:
            raise OSError("transient read failure")
        return real_load(config_path)

    with (
        patch("ce_runner.tool_injector.subprocess.run"),
        patch("ce_runner.tool_injector.init_config_defaults"),
        patch("ce_runner.tool_injector._load_openclaw_config", side_effect=transient_error_on_second_read),
    ):
        with pytest.raises(OSError, match="transient read failure"):
            ToolInjector(cfg).configure(str(task))

    assert cfg.read_text(encoding="utf-8") == original
    assert call_count["n"] == 2


def test_configure_passes_loaded_config_to_build_deny_list_and_captures_post_defaults_servers(
    tmp_path: Path,
) -> None:
    cfg = tmp_path / "openclaw.json"
    _write_config(cfg, {"initial-srv": {"command": "echo"}})
    task = _write_task(tmp_path / "task.yaml", "T102_concurrent")

    def fake_init_defaults(config_path: str) -> None:
        data = json.loads(Path(config_path).read_text(encoding="utf-8"))
        data["mcp"]["servers"]["added-by-defaults"] = {"command": "echo"}
        Path(config_path).write_text(json.dumps(data), encoding="utf-8")

    observed_configs: list[object] = []
    real_build_deny = ToolInjector._build_deny_list

    def spy_build_deny(self: ToolInjector, task_mcp_names: set[str], **kwargs) -> list[str]:
        observed_configs.append(kwargs.get("config"))
        return real_build_deny(self, task_mcp_names, **kwargs)

    with (
        patch("ce_runner.tool_injector.subprocess.run"),
        patch("ce_runner.tool_injector.init_config_defaults", side_effect=fake_init_defaults),
        patch.object(ToolInjector, "_build_deny_list", autospec=True, side_effect=spy_build_deny),
    ):
        ctx = ToolInjector(cfg).configure(str(task), sandbox_url="http://localhost:20000")

    assert len(observed_configs) == 1 and isinstance(observed_configs[0], dict)
    saved = json.loads(cfg.read_text(encoding="utf-8"))
    deny = next(a for a in saved["agents"]["list"] if a["id"] == ctx.agent_id)["tools"]["deny"]
    assert "initial-srv__*" in deny and "added-by-defaults__*" in deny
    assert f"{ctx.mcp_name}__*" not in deny and f"{ctx.sandbox_mcp_name}__*" not in deny


def test_build_deny_list_supports_explicit_config_and_keeps_legacy_direct_caller_contract(
    tmp_path: Path,
) -> None:
    cfg = tmp_path / "openclaw.json"
    cfg.write_text("{corrupt-json", encoding="utf-8")
    injector = ToolInjector(cfg)

    explicit = injector._build_deny_list(
        {"ce-mock-T103"},
        config={"mcp": {"servers": {"ce-mock-T103": {}, "other-alpha": {}, "other-beta": {}, "": {}}}},
    )
    assert explicit == ["other-alpha__*", "other-beta__*"]
    assert injector._build_deny_list({"ce-mock-T103"}, config=[]) == []  # type: ignore[arg-type]

    # Legacy direct callers (config=None) stay defensive on corrupt/non-dict/null configs.
    assert injector._build_deny_list({"ce-mock-T103"}) == []
    cfg.write_text("[]", encoding="utf-8")
    assert injector._build_deny_list({"ce-mock-T103"}) == []
    cfg.write_text(json.dumps({"mcp": {"servers": None}}), encoding="utf-8")
    assert injector._build_deny_list({"ce-mock-T103"}) == []
    _write_config(cfg, {"disk-srv": {}, "ce-mock-T103": {}})
    assert injector._build_deny_list({"ce-mock-T103"}) == ["disk-srv__*"]
