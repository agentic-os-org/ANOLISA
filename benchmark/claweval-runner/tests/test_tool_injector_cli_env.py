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

"""Regression tests for pinning OpenClaw CLI environment variables in ToolInjector."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from ce_runner.tool_injector import ToolInjector


def _write_openclaw_config(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "agents": {"defaults": {"maxConcurrent": 4}, "list": []},
                "mcp": {"servers": {}},
            }
        ),
        encoding="utf-8",
    )
    return path


def _write_task_yaml(path: Path, task_id: str = "T001_env_pin") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"task_id: {task_id}\ntools:\n  - name: demo_tool\n",
        encoding="utf-8",
    )
    return path


def test_configure_pins_openclaw_env_for_custom_config_over_stale_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    custom_dir = tmp_path / "custom_profile"
    custom_cfg = _write_openclaw_config(custom_dir / "openclaw.json")
    task_yaml = _write_task_yaml(tmp_path / "task.yaml")

    monkeypatch.setenv("OPENCLAW_CONFIG", "/stale/legacy/openclaw.json")
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", "/stale/openclaw.json")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", "/stale/state")
    monkeypatch.setenv("CE_RUNNER_TEST_MARKER", "preserve-me")

    injector = ToolInjector(custom_cfg)
    with (
        patch("ce_runner.tool_injector.init_config_defaults"),
        patch("ce_runner.tool_injector.subprocess.run") as mock_run,
    ):
        ctx = injector.configure(str(task_yaml))

    mock_run.assert_called_once()
    cmd = mock_run.call_args.args[0]
    assert cmd[:4] == ["openclaw", "agents", "add", ctx.agent_id]
    env = mock_run.call_args.kwargs.get("env")
    assert isinstance(env, dict)
    assert env["OPENCLAW_CONFIG"] == os.path.abspath(custom_cfg)
    assert env["OPENCLAW_CONFIG_PATH"] == os.path.abspath(custom_cfg)
    assert env["OPENCLAW_STATE_DIR"] == os.path.abspath(custom_dir)
    assert env["CE_RUNNER_TEST_MARKER"] == "preserve-me"
    if "PATH" in os.environ:
        assert env["PATH"] == os.environ["PATH"]
    # Parent process environment must remain untouched.
    assert os.environ["OPENCLAW_CONFIG_PATH"] == "/stale/openclaw.json"
    assert os.environ["OPENCLAW_STATE_DIR"] == "/stale/state"


def test_configure_pins_openclaw_env_from_openclaw_config_env_var(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_dir = tmp_path / "env_profile"
    env_cfg = _write_openclaw_config(env_dir / "openclaw.json")
    task_yaml = _write_task_yaml(tmp_path / "task.yaml", "T002_env_cfg")

    monkeypatch.setenv("OPENCLAW_CONFIG", str(env_cfg))
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", "/stale/openclaw.json")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", "/stale/state")

    injector = ToolInjector()
    with (
        patch("ce_runner.tool_injector.init_config_defaults"),
        patch("ce_runner.tool_injector.subprocess.run") as mock_run,
    ):
        injector.configure(str(task_yaml))

    mock_run.assert_called_once()
    env = mock_run.call_args.kwargs.get("env")
    assert isinstance(env, dict)
    assert env["OPENCLAW_CONFIG"] == os.path.abspath(env_cfg)
    assert env["OPENCLAW_CONFIG_PATH"] == os.path.abspath(env_cfg)
    assert env["OPENCLAW_STATE_DIR"] == os.path.abspath(env_dir)


def test_configure_normalizes_relative_config_path_in_cli_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    rel_cfg = "./isolated/openclaw.json"
    expected_cfg = os.path.abspath(rel_cfg)
    expected_state = os.path.abspath("./isolated")
    _write_openclaw_config(Path(expected_cfg))
    task_yaml = _write_task_yaml(tmp_path / "task.yaml", "T003_rel_cfg")

    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", "/stale/openclaw.json")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", "/stale/state")

    injector = ToolInjector(rel_cfg)
    with (
        patch("ce_runner.tool_injector.init_config_defaults"),
        patch("ce_runner.tool_injector.subprocess.run") as mock_run,
    ):
        injector.configure(str(task_yaml))

    mock_run.assert_called_once()
    env = mock_run.call_args.kwargs.get("env")
    assert isinstance(env, dict)
    assert os.path.isabs(env["OPENCLAW_CONFIG"])
    assert os.path.isabs(env["OPENCLAW_CONFIG_PATH"])
    assert os.path.isabs(env["OPENCLAW_STATE_DIR"])
    assert env["OPENCLAW_CONFIG"] == expected_cfg
    assert env["OPENCLAW_CONFIG_PATH"] == expected_cfg
    assert env["OPENCLAW_STATE_DIR"] == expected_state


def test_configure_default_home_config_overrides_stale_profile_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "home"
    default_dir = fake_home / ".openclaw"
    default_cfg = _write_openclaw_config(default_dir / "openclaw.json")
    task_yaml = _write_task_yaml(tmp_path / "task.yaml", "T004_home_cfg")

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("OPENCLAW_CONFIG", raising=False)
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", "/stale/openclaw.json")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", "/stale/state")

    injector = ToolInjector()
    with (
        patch("ce_runner.tool_injector.init_config_defaults"),
        patch("ce_runner.tool_injector.subprocess.run") as mock_run,
    ):
        injector.configure(str(task_yaml))

    mock_run.assert_called_once()
    env = mock_run.call_args.kwargs.get("env")
    assert isinstance(env, dict)
    assert env["OPENCLAW_CONFIG"] == os.path.abspath(default_cfg)
    assert env["OPENCLAW_CONFIG_PATH"] == os.path.abspath(default_cfg)
    assert env["OPENCLAW_STATE_DIR"] == os.path.abspath(default_dir)


def test_mcp_cli_helpers_pin_env_with_optional_config_path_and_zero_arg_compat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_dir = tmp_path / "env_profile"
    env_cfg = _write_openclaw_config(env_dir / "openclaw.json")
    explicit_dir = tmp_path / "explicit_profile"
    explicit_cfg = _write_openclaw_config(explicit_dir / "openclaw.json")

    monkeypatch.setenv("OPENCLAW_CONFIG", str(env_cfg))
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", "/stale/openclaw.json")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", "/stale/state")
    monkeypatch.setenv("CE_RUNNER_TEST_MARKER", "keep-mcp")

    ok = SimpleNamespace(returncode=0, stderr="")
    with patch("ce_runner.tool_injector.subprocess.run", return_value=ok) as mock_run:
        # Existing 0-extra-arg callers stay backward compatible and inherit OPENCLAW_CONFIG.
        ToolInjector._register_mcp_cli("ce-mock-t1", {"command": "python"})
        ToolInjector._unregister_mcp_cli("ce-mock-t1")
        # Explicit config_path overrides OPENCLAW_CONFIG and stale profile env vars.
        ToolInjector._register_mcp_cli(
            "ce-mock-t2", {"command": "python"}, config_path=explicit_cfg
        )
        ToolInjector._unregister_mcp_cli("ce-mock-t2", config_path=explicit_cfg)

    assert mock_run.call_count == 4
    for idx in (0, 1):
        env = mock_run.call_args_list[idx].kwargs.get("env")
        assert isinstance(env, dict)
        assert env["OPENCLAW_CONFIG"] == os.path.abspath(env_cfg)
        assert env["OPENCLAW_CONFIG_PATH"] == os.path.abspath(env_cfg)
        assert env["OPENCLAW_STATE_DIR"] == os.path.abspath(env_dir)
        assert env["CE_RUNNER_TEST_MARKER"] == "keep-mcp"

    for idx in (2, 3):
        env = mock_run.call_args_list[idx].kwargs.get("env")
        assert isinstance(env, dict)
        assert env["OPENCLAW_CONFIG"] == os.path.abspath(explicit_cfg)
        assert env["OPENCLAW_CONFIG_PATH"] == os.path.abspath(explicit_cfg)
        assert env["OPENCLAW_STATE_DIR"] == os.path.abspath(explicit_dir)
        assert env["CE_RUNNER_TEST_MARKER"] == "keep-mcp"
