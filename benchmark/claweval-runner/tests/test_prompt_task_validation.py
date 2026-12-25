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

"""Regression tests for prompt_task.py timeout handling, path resolution, and config isolation."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import httpx
import pytest


@pytest.fixture
def prompt_module(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    common = ModuleType("ce_runner._common")
    default_cfg = tmp_path / "default_state" / "openclaw.json"
    default_cfg.parent.mkdir(parents=True)
    default_cfg.write_text(
        json.dumps({"gateway": {"port": 1234, "auth": {"token": "tok"}}}),
        encoding="utf-8",
    )
    common.OPENCLAW_CONFIG = str(default_cfg)
    common._REPO_DIR = tmp_path
    common.load_task_yaml = lambda p: {"task_id": Path(p).stem}
    logs: list[str] = []
    common.log = logs.append
    fallback_sessions = tmp_path / "fallback_sessions"
    fallback_sessions.mkdir()
    common._agent_sessions_dir = lambda _agent_id: str(fallback_sessions)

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

    package = ModuleType("ce_runner")
    package.__path__ = [str(Path(__file__).parents[1] / "src/ce_runner")]
    monkeypatch.setitem(sys.modules, "ce_runner", package)
    monkeypatch.setitem(sys.modules, "ce_runner._common", common)
    monkeypatch.setitem(sys.modules, "ce_runner.infra", infra)
    monkeypatch.delenv("OPENCLAW_CONFIG", raising=False)

    path = Path(__file__).parents[1] / "scripts/prompt_task.py"
    spec = importlib.util.spec_from_file_location("prompt_task_validation_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, logs, tmp_path


def test_send_prompt_logs_specific_timeout_diagnostic(
    prompt_module, monkeypatch: pytest.MonkeyPatch
) -> None:
    module, logs, _ = prompt_module

    def timed_out(*_args, **_kwargs):
        raise httpx.ReadTimeout("timed out reading response")

    monkeypatch.setattr(httpx, "post", timed_out)
    assert module._send_prompt("ping", "agent", 30) == ""
    assert any("timed out after 150s" in msg for msg in logs)


def test_resolve_sessions_dir_honors_patched_openclaw_config(
    prompt_module, monkeypatch: pytest.MonkeyPatch
) -> None:
    module, _, tmp_path = prompt_module
    patched_dir = tmp_path / "patched_state"
    patched_cfg = patched_dir / "openclaw.json"
    monkeypatch.setattr(module, "OPENCLAW_CONFIG", str(patched_cfg))
    resolved = module.resolve_openclaw_config_path()
    assert resolved == patched_cfg
    sessions_dir = module._resolve_sessions_dir("ClawEval-T1", None, resolved)
    assert sessions_dir == patched_dir / "agents" / "claweval-t1" / "sessions"


@pytest.mark.parametrize("bad_timeout", ["0", "-1", "-200"])
def test_non_positive_timeout_fails_before_gateway_or_sandbox(
    prompt_module, monkeypatch: pytest.MonkeyPatch, bad_timeout: str
) -> None:
    module, logs, tmp_path = prompt_module
    task_file = tmp_path / "task.yaml"
    task_file.write_text("task_id: T001\n", encoding="utf-8")
    monkeypatch.setattr(
        sys, "argv", ["prompt_task.py", str(task_file), "--timeout", bad_timeout]
    )
    with pytest.raises(SystemExit) as exc:
        module.main()
    assert exc.value.code == 1
    assert any("--timeout must be a positive integer" in msg for msg in logs)


def test_directory_without_task_yaml_exits_cleanly(
    prompt_module, monkeypatch: pytest.MonkeyPatch
) -> None:
    module, logs, tmp_path = prompt_module
    empty_dir = tmp_path / "empty_task_dir"
    empty_dir.mkdir()
    monkeypatch.setattr(sys, "argv", ["prompt_task.py", str(empty_dir)])
    with pytest.raises(SystemExit) as exc:
        module.main()
    assert exc.value.code == 1
    assert any("task.yaml not found" in msg for msg in logs)


def test_yml_task_file_is_not_rewritten_as_directory(
    prompt_module, monkeypatch: pytest.MonkeyPatch
) -> None:
    module, logs, tmp_path = prompt_module
    yml_file = tmp_path / "custom_task.yml"
    yml_file.write_text("task_id: custom_task\n", encoding="utf-8")
    loaded_paths: list[str] = []
    monkeypatch.setattr(
        module,
        "load_task_yaml",
        lambda p: (loaded_paths.append(p), {"task_id": "custom_task"})[1],
    )
    monkeypatch.setattr(module, "check_gateway", lambda _cp: 0)
    monkeypatch.setattr(sys, "argv", ["prompt_task.py", str(yml_file)])
    with pytest.raises(SystemExit) as exc:
        module.main()
    assert exc.value.code == 1
    assert loaded_paths == [str(yml_file)]
    assert any("gateway is not running" in msg for msg in logs)


def test_resolve_openclaw_config_path_guards_home_tilde_spaces_and_controls(
    prompt_module, monkeypatch: pytest.MonkeyPatch
) -> None:
    module, _, tmp_path = prompt_module
    fake_home, work_dir = tmp_path / "home", tmp_path / "work"
    fake_home.mkdir()
    work_dir.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.chdir(work_dir)
    assert module.resolve_openclaw_config_path("./~/openclaw.json") == work_dir / "~" / "openclaw.json"
    assert module.resolve_openclaw_config_path("~/openclaw.json") == fake_home / "openclaw.json"
    spaced_cfg = tmp_path / "state dir " / "openclaw.json"
    monkeypatch.setenv("OPENCLAW_CONFIG", str(spaced_cfg))
    assert module.resolve_openclaw_config_path() == spaced_cfg
    assert module.resolve_openclaw_config_path(str(spaced_cfg)) == spaced_cfg
    monkeypatch.delenv("OPENCLAW_CONFIG", raising=False)
    for key in ("HOME", "USERPROFILE", "HOMEPATH", "HOMEDRIVE"):
        monkeypatch.setenv(key, "   ")
    assert module.resolve_openclaw_config_path(str(spaced_cfg)) == spaced_cfg
    for arg in ("~/openclaw.json", None):
        with pytest.raises(ValueError, match="home directory is unavailable or blank"):
            module.resolve_openclaw_config_path(arg)
    with pytest.raises(ValueError, match="must not be empty"):
        module.resolve_openclaw_config_path("   ")
    for bad in ("bad\x00.json", "bad\n.json", "bad\x85.json"):
        with pytest.raises(ValueError, match="control characters"):
            module.resolve_openclaw_config_path(bad)


@pytest.mark.parametrize("case", ["blank", "control", "tilde_no_home", "dir", "trailing_sep", "non_dir_ancestor"])
def test_main_rejects_invalid_config_path_before_gateway_or_task_load(
    prompt_module, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    module, logs, tmp_path = prompt_module
    (tmp_path / "task.yaml").write_text("task_id: T001\n", encoding="utf-8")
    cfg_dir, blocker = tmp_path / "cfg_dir", tmp_path / "not_a_dir"
    cfg_dir.mkdir()
    blocker.write_text("x", encoding="utf-8")
    if case == "tilde_no_home":
        for key in ("HOME", "USERPROFILE", "HOMEPATH", "HOMEDRIVE"):
            monkeypatch.setenv(key, "")
    cfg_map = {
        "blank": "   ", "control": "bad\x85.json", "tilde_no_home": "~/openclaw.json",
        "dir": str(cfg_dir), "trailing_sep": f"{blocker}/", "non_dir_ancestor": str(blocker / "openclaw.json"),
    }
    monkeypatch.setattr(module, "load_task_yaml", lambda _p: pytest.fail("must not load task"))
    monkeypatch.setattr(sys, "argv", ["prompt_task.py", str(tmp_path / "task.yaml"), "--config", cfg_map[case]])
    with pytest.raises(SystemExit) as exc:
        module.main()
    assert exc.value.code == 1 and any("Invalid OpenClaw config path" in msg for msg in logs)
