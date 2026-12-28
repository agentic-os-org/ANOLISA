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

"""Regression tests for setup gateway config, port checks, and docker failures."""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

RUNNER_ROOT = Path(__file__).resolve().parents[1]
SETUP_ENV_SCRIPT = RUNNER_ROOT / "scripts" / "setup_env.py"
CHECK_ENV_SCRIPT = RUNNER_ROOT / "scripts" / "check_openclaw_env.py"


def _load_script(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _gateway_running_run(calls: list[tuple[list[str], dict[str, str] | None]]):
    def fake_run(cmd, check=True, timeout=300, env=None):
        calls.append((list(cmd), env))
        out = "runtime: running" if cmd[:2] == ["openclaw", "gateway"] else ""
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

    return fake_run


def test_gateway_commands_pin_custom_config_env(tmp_path, monkeypatch):
    config = tmp_path / "custom.json"
    config.write_text('{"gateway": {"port": 18789}}', encoding="utf-8")
    setup_env = _load_script("setup_env_gateway_env", SETUP_ENV_SCRIPT)
    calls: list[tuple[list[str], dict[str, str] | None]] = []
    monkeypatch.setattr(setup_env, "run", _gateway_running_run(calls))

    setup_env.setup_openclaw_config(config_path=config)
    setup_env.ensure_openclaw_gateway(config_path=config)
    setup_env.verify_installation(config_path=config)

    gateway_calls = [
        (cmd, env) for cmd, env in calls if cmd[:2] == ["openclaw", "gateway"]
    ]
    assert gateway_calls
    for cmd, env in gateway_calls:
        assert env is not None, cmd
        assert env["OPENCLAW_CONFIG"] == str(config)
        assert env["OPENCLAW_CONFIG_PATH"] == str(config)
    assert any(cmd[:3] == ["openclaw", "gateway", "restart"] for cmd, _ in gateway_calls)
    configure_calls = [
        cmd for cmd, _ in calls if any("configure_openclaw.py" in arg for arg in cmd)
    ]
    assert configure_calls and configure_calls[0][-2:] == ["--config", str(config)]


def test_start_gateway_pins_config_for_status_install_and_status(tmp_path, monkeypatch):
    config = tmp_path / "custom.json"
    config.write_text("{}", encoding="utf-8")
    setup_env = _load_script("setup_env_gateway_install", SETUP_ENV_SCRIPT)
    calls: list[tuple[list[str], dict[str, str] | None]] = []
    status_count = 0

    def fake_run(cmd, check=True, timeout=300, env=None):
        nonlocal status_count
        calls.append((list(cmd), env))
        if cmd[:3] == ["openclaw", "gateway", "status"]:
            status_count += 1
            if status_count == 1:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="service is not installed", stderr=""
                )
            return subprocess.CompletedProcess(cmd, 0, stdout="runtime: running", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(setup_env, "run", fake_run)

    assert setup_env._start_gateway(config_path=config) is True
    gateway_calls = [
        (cmd, env) for cmd, env in calls if cmd[:2] == ["openclaw", "gateway"]
    ]
    assert any(cmd[:3] == ["openclaw", "gateway", "install"] for cmd, _ in gateway_calls)
    assert all(env is not None for _, env in gateway_calls)
    assert all(env["OPENCLAW_CONFIG_PATH"] == str(config) for _, env in gateway_calls)


@pytest.mark.parametrize("bad_port", [0, "", False, True, -1, 70000, "18789", 1.5])
def test_check_mode_rejects_invalid_gateway_ports(tmp_path, bad_port, capsys):
    setup_env = _load_script("setup_env_bad_port", SETUP_ENV_SCRIPT)
    config = tmp_path / "openclaw.json"
    config.write_text(
        json.dumps(
            {
                "gateway": {
                    "port": bad_port,
                    "auth": {"token": "fixture"},
                    "http": {"endpoints": {"chatCompletions": {"enabled": True}}},
                }
            }
        ),
        encoding="utf-8",
    )
    claw_eval = tmp_path / "claw-eval"
    task = claw_eval / "tasks" / "T001"
    task.mkdir(parents=True)
    (claw_eval / "pyproject.toml").write_text("[project]\nname = 'fixture'\n", encoding="utf-8")
    (task / "task.yaml").write_text("task_id: T001\n", encoding="utf-8")
    (claw_eval / "config.yaml").write_text(
        "model:\n  api_key: k\n  base_url: u\n  model_id: m\n"
        "judge:\n  api_key: k\n  base_url: u\n  model_id: m\n",
        encoding="utf-8",
    )

    with (
        patch.object(setup_env, "CLAW_EVAL_DIR", claw_eval),
        patch.object(setup_env, "CLAW_EVAL_TASKS_DIR", claw_eval / "tasks"),
        patch.object(setup_env, "check_prerequisites", return_value=([], [])),
        patch.object(setup_env, "_scan_missing_fixtures", return_value={}),
        patch("importlib.import_module", return_value=MagicMock()),
        patch("shutil.which", return_value="/usr/bin/fake"),
        patch(
            "subprocess.run",
            return_value=subprocess.CompletedProcess([], 0, stdout="", stderr=""),
        ),
        pytest.raises(SystemExit) as exc_info,
    ):
        setup_env.run_check_mode(config_path=config)

    assert exc_info.value.code == 1
    out = capsys.readouterr().out
    assert "gateway.port must be an integer between 1 and 65535" in out
    assert "openclaw config well-formed" not in out
    assert "All checks passed" not in out


def test_docker_ls_failure_is_reported_and_fails_fix_env(tmp_path, monkeypatch, capsys):
    mod = _load_script("check_openclaw_env_docker_failure", CHECK_ENV_SCRIPT)
    failed = SimpleNamespace(
        returncode=1, stdout="", stderr="Cannot connect to the Docker daemon\n"
    )

    with patch.object(mod.subprocess, "run", return_value=failed):
        issues = mod.check_docker_containers()
    assert issues == [
        "docker container ls failed (status 1): Cannot connect to the Docker daemon"
    ]

    with patch.object(mod.subprocess, "run", return_value=failed):
        removed = mod._fix_docker_containers()
    assert removed == []
    output = capsys.readouterr().out
    assert "docker container ls failed (status 1)" in output
    assert "Cannot connect to the Docker daemon" in output

    with (
        patch.object(mod, "OPENCLAW_CONFIG", tmp_path / "missing-openclaw.json"),
        patch.object(mod, "_fix_processes", return_value=[]),
        patch.object(mod, "_fix_filesystem", return_value=[]),
        patch.object(mod, "check_config", return_value=[]),
        patch.object(mod, "check_filesystem", return_value=[]),
        patch.object(mod, "check_processes", return_value=[]),
        patch.object(mod.subprocess, "run", return_value=failed),
    ):
        assert mod.fix_env() is False
    output = capsys.readouterr().out
    assert "issue(s) remain after cleanup" in output
    assert "docker container ls failed (status 1)" in output


def _verify_fake_run(
    *,
    gateway_stdout: str = "",
    gateway_stderr: str = "",
    docker_code: int = 0,
    docker_stderr: str = "",
):
    def fake_run(cmd, check=True, timeout=300, env=None):
        if cmd[:3] == ["openclaw", "gateway", "status"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout=gateway_stdout, stderr=gateway_stderr
            )
        if cmd[:2] == ["docker", "info"]:
            return subprocess.CompletedProcess(cmd, docker_code, stdout="", stderr=docker_stderr)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    return fake_run


def test_verify_installation_does_not_report_stopped_gateway_as_running(
    tmp_path, monkeypatch, capsys
):
    setup_env = _load_script("setup_env_verify_stopped_gateway", SETUP_ENV_SCRIPT)
    config = tmp_path / "openclaw.json"
    config.write_text('{"gateway": {"port": 18789}}', encoding="utf-8")
    monkeypatch.setattr(
        setup_env,
        "run",
        _verify_fake_run(
            gateway_stdout="Service: stopped (not running)\nGateway runtime: stopped\n"
        ),
    )

    setup_env.verify_installation(config_path=config)

    out = capsys.readouterr().out
    assert "openclaw gateway not running" in out
    assert "openclaw gateway running" not in out


@pytest.mark.parametrize(
    ("gateway_stdout", "gateway_stderr"),
    [("runtime: running\n", ""), ("", "Runtime running\n")],
)
def test_verify_installation_accepts_running_gateway_status(
    tmp_path, monkeypatch, capsys, gateway_stdout, gateway_stderr
):
    setup_env = _load_script("setup_env_verify_running_gateway", SETUP_ENV_SCRIPT)
    config = tmp_path / "openclaw.json"
    config.write_text('{"gateway": {"port": 18789}}', encoding="utf-8")
    monkeypatch.setattr(
        setup_env,
        "run",
        _verify_fake_run(
            gateway_stdout=gateway_stdout, gateway_stderr=gateway_stderr
        ),
    )

    setup_env.verify_installation(config_path=config)

    out = capsys.readouterr().out
    assert "openclaw gateway running" in out
    assert "openclaw gateway not running" not in out


def test_verify_installation_reports_docker_info_failure(tmp_path, monkeypatch, capsys):
    setup_env = _load_script("setup_env_verify_docker_failure", SETUP_ENV_SCRIPT)
    config = tmp_path / "openclaw.json"
    config.write_text('{"gateway": {"port": 18789}}', encoding="utf-8")
    monkeypatch.setattr(
        setup_env,
        "run",
        _verify_fake_run(
            gateway_stdout="runtime: running\n",
            docker_code=1,
            docker_stderr="Cannot connect to the Docker daemon\n",
        ),
    )

    with pytest.raises(SystemExit) as exc_info:
        setup_env.verify_installation(config_path=config)

    assert exc_info.value.code == 1
    out = capsys.readouterr().out
    assert "Docker daemon is not running (run `docker info` to verify)" in out
    assert "Docker running" not in out
