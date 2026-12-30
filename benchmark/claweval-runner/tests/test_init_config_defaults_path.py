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

"""Regression tests ensuring init_config_defaults targets the configured OpenClaw config."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from ce_runner import _common, tool_injector  # noqa: E402
from ce_runner.tool_injector import ToolInjector  # noqa: E402

INITIAL_CONFIG = '{"gateway": {"port": 18789}}\n'


def _stub_claw_eval(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, attrs in {
        "claw_eval": {},
        "claw_eval.config": {"SandboxConfig": lambda image: SimpleNamespace(image=image)},
        "claw_eval.models": {},
        "claw_eval.models.task": {"TaskDefinition": SimpleNamespace(from_yaml=lambda path: path)},
        "claw_eval.runner": {},
        "claw_eval.runner.sandbox_runner": {"SandboxRunner": lambda config: config},
    }.items():
        module = ModuleType(name)
        module.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, name, module)


def _assert_defaults_applied(config: dict) -> None:
    defaults = config["agents"]["defaults"]
    assert defaults["heartbeat"]["every"] == "0m"
    assert defaults["params"]["temperature"] == 0
    assert defaults["skipBootstrap"] is True
    assert config["commands"]["mcp"] is True
    assert config["gateway"]["http"]["endpoints"]["chatCompletions"]["enabled"] is True


def _set_home(monkeypatch: pytest.MonkeyPatch, home: Path) -> Path:
    home.mkdir(parents=True, exist_ok=True)
    for var in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(var, str(home))
    home_cfg = home / ".openclaw" / "openclaw.json"
    home_cfg.parent.mkdir(parents=True, exist_ok=True)
    home_cfg.write_text(INITIAL_CONFIG, encoding="utf-8")
    return home_cfg


def test_init_config_defaults_updates_explicit_path_without_touching_env_or_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home_cfg = _set_home(monkeypatch, tmp_path / "home")
    env_cfg = tmp_path / "env" / "openclaw.json"
    env_cfg.parent.mkdir()
    env_cfg.write_text(INITIAL_CONFIG, encoding="utf-8")
    custom_cfg = tmp_path / "custom" / "-openclaw.json"
    custom_cfg.parent.mkdir()
    custom_cfg.write_text(INITIAL_CONFIG, encoding="utf-8")

    monkeypatch.setenv("OPENCLAW_CONFIG", str(env_cfg))
    monkeypatch.delenv("CE_RESERVE_TOKENS", raising=False)

    _common.init_config_defaults(custom_cfg)

    _assert_defaults_applied(json.loads(custom_cfg.read_text(encoding="utf-8")))
    assert env_cfg.read_text(encoding="utf-8") == INITIAL_CONFIG
    assert home_cfg.read_text(encoding="utf-8") == INITIAL_CONFIG


def test_init_config_defaults_without_arg_honors_module_override_then_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home_cfg = _set_home(monkeypatch, tmp_path / "home")
    env_cfg = tmp_path / "env_openclaw.json"
    override_cfg = tmp_path / "override_openclaw.json"
    env_cfg.write_text(INITIAL_CONFIG, encoding="utf-8")
    override_cfg.write_text(INITIAL_CONFIG, encoding="utf-8")

    monkeypatch.setenv("OPENCLAW_CONFIG", str(env_cfg))
    monkeypatch.delenv("CE_RESERVE_TOKENS", raising=False)
    monkeypatch.setattr(_common, "OPENCLAW_CONFIG", str(override_cfg))

    _common.init_config_defaults()

    _assert_defaults_applied(json.loads(override_cfg.read_text(encoding="utf-8")))
    assert env_cfg.read_text(encoding="utf-8") == INITIAL_CONFIG
    assert home_cfg.read_text(encoding="utf-8") == INITIAL_CONFIG


def test_tool_injector_configure_applies_defaults_to_target_config_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home_cfg = _set_home(monkeypatch, tmp_path / "home")
    env_cfg = tmp_path / "env_openclaw.json"
    custom_cfg = tmp_path / "custom_openclaw.json"
    env_cfg.write_text(INITIAL_CONFIG, encoding="utf-8")
    custom_cfg.write_text(INITIAL_CONFIG, encoding="utf-8")
    task_yaml = tmp_path / "task.yaml"
    task_yaml.write_text("task_id: T001\ntools:\n  - cal_list\n", encoding="utf-8")

    monkeypatch.setenv("OPENCLAW_CONFIG", str(env_cfg))
    monkeypatch.delenv("CE_RESERVE_TOKENS", raising=False)

    real_run = subprocess.run

    def fake_run(cmd, *args, **kwargs):
        if cmd and cmd[0] == "openclaw":
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return real_run(cmd, *args, **kwargs)

    with patch("subprocess.run", side_effect=fake_run):
        ToolInjector(custom_cfg).configure(str(task_yaml))

    saved = json.loads(custom_cfg.read_text(encoding="utf-8"))
    _assert_defaults_applied(saved)
    assert "ce-mock-T001" in saved["mcp"]["servers"]
    assert env_cfg.read_text(encoding="utf-8") == INITIAL_CONFIG
    assert home_cfg.read_text(encoding="utf-8") == INITIAL_CONFIG


def test_setup_parallel_workers_applies_defaults_to_target_config_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_claw_eval(monkeypatch)
    home_cfg = _set_home(monkeypatch, tmp_path / "home")
    env_cfg = tmp_path / "env_openclaw.json"
    custom_cfg = tmp_path / "custom_openclaw.json"
    env_cfg.write_text(INITIAL_CONFIG, encoding="utf-8")
    custom_cfg.write_text(INITIAL_CONFIG, encoding="utf-8")
    task_yaml = tmp_path / "task.yaml"
    task_yaml.write_text("task_id: T002\ntools:\n  - mail_list\n", encoding="utf-8")

    monkeypatch.setenv("OPENCLAW_CONFIG", str(env_cfg))
    monkeypatch.delenv("CE_RESERVE_TOKENS", raising=False)

    ToolInjector(custom_cfg).setup_parallel_workers([str(task_yaml)], parallel=1)

    saved = json.loads(custom_cfg.read_text(encoding="utf-8"))
    _assert_defaults_applied(saved)
    assert "ce-mock-T002" in saved["mcp"]["servers"]
    assert env_cfg.read_text(encoding="utf-8") == INITIAL_CONFIG
    assert home_cfg.read_text(encoding="utf-8") == INITIAL_CONFIG


def test_setup_parallel_workers_rejects_bad_config_or_duplicate_tasks_before_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_claw_eval(monkeypatch)
    calls: list[object] = []
    monkeypatch.setattr(tool_injector, "init_config_defaults", calls.append)

    bad_cfg = tmp_path / "bad_openclaw.json"
    bad_cfg.write_text('{"ratio": 1e400}\n', encoding="utf-8")
    t1 = tmp_path / "t1.yaml"
    t1.write_text("task_id: T003\ntools: []\n", encoding="utf-8")
    with pytest.raises(ValueError, match="cannot update OpenClaw config"):
        ToolInjector(bad_cfg).setup_parallel_workers([str(t1)], parallel=1)
    assert calls == []

    good_cfg = tmp_path / "good_openclaw.json"
    good_cfg.write_text(INITIAL_CONFIG, encoding="utf-8")
    t2 = tmp_path / "t2.yaml"
    t2.write_text("task_id: T003\ntools: []\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Duplicate task_id"):
        ToolInjector(good_cfg).setup_parallel_workers([str(t1), str(t2)], parallel=2)
    assert calls == []
    assert good_cfg.read_text(encoding="utf-8") == INITIAL_CONFIG
