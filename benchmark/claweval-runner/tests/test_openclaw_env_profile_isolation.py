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

"""Offline regression tests for stripping ambient OPENCLAW_HOME / OPENCLAW_PROFILE."""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import socket
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

RUNNER_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = RUNNER_ROOT / "src"
SETUP_ENV_SCRIPT = RUNNER_ROOT / "scripts" / "setup_env.py"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from ce_runner import infra, preflight  # noqa: E402
from ce_runner.tool_injector import ToolInjector, _openclaw_cli_env  # noqa: E402

_REAL_SOCKET = socket.socket
_REAL_IMPORT_MODULE = importlib.import_module
_CHECKED_MODULES = frozenset(
    {"yaml", "httpx", "fastapi", "uvicorn", "docker", "openai", "mcp", "pydantic"}
)


def _load_setup_env(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SETUP_ENV_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_openclaw_config(path: Path, port: int = 18789) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "gateway": {
                    "mode": "local",
                    "port": port,
                    "auth": {"token": "fixture-token"},
                    "http": {"endpoints": {"chatCompletions": {"enabled": True}}},
                },
                "agents": {"defaults": {"maxConcurrent": 4}, "list": []},
                "mcp": {"servers": {}},
            }
        ),
        encoding="utf-8",
    )
    return path


def _write_task_yaml(path: Path, task_id: str = "T001_profile_iso") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"task_id: {task_id}\ntools:\n  - name: demo_tool\n",
        encoding="utf-8",
    )
    return path


def _prepare_claw_eval(tmp_path: Path) -> Path:
    claw_eval = tmp_path / "claw-eval"
    task = claw_eval / "tasks" / "T001"
    task.mkdir(parents=True)
    (claw_eval / "pyproject.toml").write_text(
        "[project]\nname = 'fixture'\n", encoding="utf-8"
    )
    (task / "task.yaml").write_text("task_id: T001\n", encoding="utf-8")
    (claw_eval / "config.yaml").write_text(
        "model:\n  api_key: k\n  base_url: https://example.invalid/v1\n  model_id: m\n"
        "judge:\n  api_key: k\n  base_url: https://example.invalid/v1\n  model_id: j\n",
        encoding="utf-8",
    )
    return claw_eval


def _import_or_stub(name: str, package: str | None = None):
    if name in _CHECKED_MODULES and package is None:
        return object()
    return _REAL_IMPORT_MODULE(name, package)


class _MockPortsFreeSocket(_REAL_SOCKET):
    """Allow real TCP connections while keeping mock ports 9100-9116 free."""

    def bind(self, address) -> None:
        if (
            isinstance(address, tuple)
            and len(address) == 2
            and address[0] == "127.0.0.1"
            and 9100 <= address[1] <= 9116
        ):
            return None
        return super().bind(address)


def _assert_pinned_profile_env(
    env: dict[str, str] | None,
    expected_cfg: str,
    marker_key: str,
    marker_val: str,
) -> None:
    assert isinstance(env, dict)
    assert os.path.isabs(expected_cfg)
    assert env["OPENCLAW_CONFIG"] == expected_cfg
    assert env["OPENCLAW_CONFIG_PATH"] == expected_cfg
    assert env["OPENCLAW_STATE_DIR"] == os.path.dirname(expected_cfg)
    assert "OPENCLAW_HOME" not in env
    assert "OPENCLAW_PROFILE" not in env
    assert env[marker_key] == marker_val


def test_tool_injector_openclaw_cli_env_strips_home_and_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    fake_home = tmp_path / "home"
    rel_cfg = "./isolated/openclaw.json"
    _write_openclaw_config(tmp_path / "isolated" / "openclaw.json")
    _write_openclaw_config(fake_home / "env-profile" / "openclaw.json")
    _write_openclaw_config(fake_home / ".openclaw" / "openclaw.json")

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("OPENCLAW_CONFIG", "~/env-profile/openclaw.json")
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", "/stale/openclaw.json")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", "/stale/state")
    monkeypatch.setenv("OPENCLAW_HOME", "/stale/openclaw-home")
    monkeypatch.setenv("OPENCLAW_PROFILE", "staging-profile")
    monkeypatch.setenv("CE_PROFILE_ISO_MARKER", "keep-tool-injector")

    # 1. Explicit relative config_path
    env_explicit = _openclaw_cli_env(rel_cfg)
    _assert_pinned_profile_env(
        env_explicit,
        os.path.abspath(rel_cfg),
        "CE_PROFILE_ISO_MARKER",
        "keep-tool-injector",
    )

    # 2. Inherited OPENCLAW_CONFIG env var
    env_from_var = _openclaw_cli_env()
    _assert_pinned_profile_env(
        env_from_var,
        os.path.abspath(fake_home / "env-profile" / "openclaw.json"),
        "CE_PROFILE_ISO_MARKER",
        "keep-tool-injector",
    )

    # 3. Default ~/.openclaw/openclaw.json fallback
    monkeypatch.delenv("OPENCLAW_CONFIG", raising=False)
    env_default = _openclaw_cli_env()
    _assert_pinned_profile_env(
        env_default,
        os.path.abspath(fake_home / ".openclaw" / "openclaw.json"),
        "CE_PROFILE_ISO_MARKER",
        "keep-tool-injector",
    )

    # Parent environment must remain completely unmutated.
    assert os.environ["OPENCLAW_HOME"] == "/stale/openclaw-home"
    assert os.environ["OPENCLAW_PROFILE"] == "staging-profile"
    assert os.environ["OPENCLAW_CONFIG_PATH"] == "/stale/openclaw.json"
    assert os.environ["OPENCLAW_STATE_DIR"] == "/stale/state"


def test_tool_injector_configure_and_mcp_cli_strip_home_and_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_cfg = _write_openclaw_config(tmp_path / "env_profile" / "openclaw.json")
    custom_cfg = _write_openclaw_config(tmp_path / "custom_profile" / "openclaw.json")
    task_yaml = _write_task_yaml(tmp_path / "task.yaml")

    monkeypatch.setenv("OPENCLAW_CONFIG", str(env_cfg))
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", "/stale/openclaw.json")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", "/stale/state")
    monkeypatch.setenv("OPENCLAW_HOME", "/stale/openclaw-home")
    monkeypatch.setenv("OPENCLAW_PROFILE", "staging-profile")
    monkeypatch.setenv("CE_PROFILE_ISO_MARKER", "keep-tool-cli")

    ok = SimpleNamespace(returncode=0, stderr="")
    injector = ToolInjector(custom_cfg)
    with (
        patch("ce_runner.tool_injector.init_config_defaults"),
        patch("ce_runner.tool_injector.subprocess.run", return_value=ok) as mock_run,
    ):
        ctx = injector.configure(str(task_yaml))
        ToolInjector._register_mcp_cli("ce-mock-env", {"command": "python"})
        ToolInjector._unregister_mcp_cli("ce-mock-env")
        ToolInjector._register_mcp_cli(
            "ce-mock-custom", {"command": "python"}, config_path=custom_cfg
        )
        ToolInjector._unregister_mcp_cli("ce-mock-custom", config_path=custom_cfg)

    assert mock_run.call_count == 5
    assert mock_run.call_args_list[0].args[0][:4] == [
        "openclaw",
        "agents",
        "add",
        ctx.agent_id,
    ]
    assert mock_run.call_args_list[1].args[0][:3] == ["openclaw", "mcp", "set"]
    assert mock_run.call_args_list[2].args[0][:3] == ["openclaw", "mcp", "unset"]
    assert mock_run.call_args_list[3].args[0][:3] == ["openclaw", "mcp", "set"]
    assert mock_run.call_args_list[4].args[0][:3] == ["openclaw", "mcp", "unset"]

    expected_targets = [
        os.path.abspath(custom_cfg),
        os.path.abspath(env_cfg),
        os.path.abspath(env_cfg),
        os.path.abspath(custom_cfg),
        os.path.abspath(custom_cfg),
    ]
    for call, expected_cfg in zip(mock_run.call_args_list, expected_targets):
        _assert_pinned_profile_env(
            call.kwargs.get("env"),
            expected_cfg,
            "CE_PROFILE_ISO_MARKER",
            "keep-tool-cli",
        )

    assert os.environ["OPENCLAW_HOME"] == "/stale/openclaw-home"
    assert os.environ["OPENCLAW_PROFILE"] == "staging-profile"


def test_infra_gateway_env_strips_home_and_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    fake_home = tmp_path / "home"
    rel_cfg = "./gw-isolated/openclaw.json"

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("OPENCLAW_CONFIG", "~/env-gw/openclaw.json")
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", "/stale/openclaw.json")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", "/stale/state")
    monkeypatch.setenv("OPENCLAW_HOME", "/stale/openclaw-home")
    monkeypatch.setenv("OPENCLAW_PROFILE", "staging-profile")
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/custom/runtime")
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/custom/bus")
    monkeypatch.setenv("CE_PROFILE_ISO_MARKER", "keep-infra")

    env_explicit = infra._gateway_env(rel_cfg)
    _assert_pinned_profile_env(
        env_explicit,
        os.path.abspath(rel_cfg),
        "CE_PROFILE_ISO_MARKER",
        "keep-infra",
    )
    assert env_explicit["XDG_RUNTIME_DIR"] == "/custom/runtime"
    assert env_explicit["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/custom/bus"

    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)
    env_from_var = infra._gateway_env()
    _assert_pinned_profile_env(
        env_from_var,
        os.path.abspath(fake_home / "env-gw" / "openclaw.json"),
        "CE_PROFILE_ISO_MARKER",
        "keep-infra",
    )
    uid = os.getuid()
    assert env_from_var["XDG_RUNTIME_DIR"] == f"/run/user/{uid}"
    assert env_from_var["DBUS_SESSION_BUS_ADDRESS"] == f"unix:path=/run/user/{uid}/bus"

    monkeypatch.delenv("OPENCLAW_CONFIG", raising=False)
    env_default = infra._gateway_env()
    _assert_pinned_profile_env(
        env_default,
        os.path.abspath(fake_home / ".openclaw" / "openclaw.json"),
        "CE_PROFILE_ISO_MARKER",
        "keep-infra",
    )

    assert os.environ["OPENCLAW_HOME"] == "/stale/openclaw-home"
    assert os.environ["OPENCLAW_PROFILE"] == "staging-profile"


def test_infra_stop_and_restart_gateway_strip_openclaw_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    env_cfg = _write_openclaw_config(tmp_path / "env-gw" / "openclaw.json")
    rel_cfg = "./explicit-gw/openclaw.json"
    _write_openclaw_config(tmp_path / "explicit-gw" / "openclaw.json", port=18789)

    monkeypatch.setenv("OPENCLAW_CONFIG", str(env_cfg))
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", "/stale/openclaw.json")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", "/stale/state")
    monkeypatch.setenv("OPENCLAW_HOME", "/stale/openclaw-home")
    monkeypatch.setenv("OPENCLAW_PROFILE", "staging-profile")
    monkeypatch.setenv("CE_PROFILE_ISO_MARKER", "keep-gw-ops")

    ok = subprocess.CompletedProcess(
        args=["openclaw", "gateway"], returncode=0, stdout=b"", stderr=b""
    )
    with (
        patch.object(infra, "_check_user_bus"),
        patch.object(infra.time, "sleep"),
        patch.object(
            infra.httpx, "get", return_value=SimpleNamespace(status_code=200)
        ),
        patch.object(infra.subprocess, "run", return_value=ok) as mock_run,
    ):
        infra.stop_gateway()
        infra.stop_gateway(rel_cfg)
        assert infra.restart_gateway(rel_cfg, 18789) is True

    assert mock_run.call_count == 3
    assert mock_run.call_args_list[0].args[0] == ["openclaw", "gateway", "stop"]
    assert mock_run.call_args_list[1].args[0] == ["openclaw", "gateway", "stop"]
    assert mock_run.call_args_list[2].args[0] == ["openclaw", "gateway", "restart"]

    expected_targets = [
        os.path.abspath(env_cfg),
        os.path.abspath(rel_cfg),
        os.path.abspath(rel_cfg),
    ]
    for call, expected_cfg in zip(mock_run.call_args_list, expected_targets):
        _assert_pinned_profile_env(
            call.kwargs.get("env"),
            expected_cfg,
            "CE_PROFILE_ISO_MARKER",
            "keep-gw-ops",
        )

    assert os.environ["OPENCLAW_HOME"] == "/stale/openclaw-home"
    assert os.environ["OPENCLAW_PROFILE"] == "staging-profile"


def test_setup_env_gateway_env_and_commands_strip_openclaw_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup_env = _load_setup_env("setup_env_profile_iso_gw")
    monkeypatch.chdir(tmp_path)
    fake_home = tmp_path / "home"
    rel_cfg = "./setup-iso/openclaw.json"
    _write_openclaw_config(tmp_path / "setup-iso" / "openclaw.json")
    _write_openclaw_config(tmp_path / "env-setup" / "openclaw.json")
    _write_openclaw_config(fake_home / ".openclaw" / "openclaw.json")

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("OPENCLAW_CONFIG", "./env-setup/openclaw.json")
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", "/stale/openclaw.json")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", "/stale/state")
    monkeypatch.setenv("OPENCLAW_HOME", "/stale/openclaw-home")
    monkeypatch.setenv("OPENCLAW_PROFILE", "staging-profile")
    monkeypatch.setenv("CE_PROFILE_ISO_MARKER", "keep-setup")

    # 1. Direct _gateway_env calls (explicit, env var, default home)
    _assert_pinned_profile_env(
        setup_env._gateway_env(rel_cfg),
        os.path.abspath(rel_cfg),
        "CE_PROFILE_ISO_MARKER",
        "keep-setup",
    )
    _assert_pinned_profile_env(
        setup_env._gateway_env(),
        os.path.abspath("./env-setup/openclaw.json"),
        "CE_PROFILE_ISO_MARKER",
        "keep-setup",
    )
    monkeypatch.delenv("OPENCLAW_CONFIG", raising=False)
    _assert_pinned_profile_env(
        setup_env._gateway_env(),
        os.path.abspath(fake_home / ".openclaw" / "openclaw.json"),
        "CE_PROFILE_ISO_MARKER",
        "keep-setup",
    )

    # 2. Gateway lifecycle commands: status, install, start, restart
    captured: list[tuple[list[str], dict[str, str] | None]] = []
    status_responses = iter(
        [
            "service not found",
            "runtime: stopped",
        ]
    )

    def fake_run(cmd, *, check=True, timeout=300, env=None):
        cmd_list = list(cmd)
        if cmd_list[:2] == ["openclaw", "gateway"]:
            captured.append((cmd_list, env))
            if cmd_list[2] == "status":
                return subprocess.CompletedProcess(
                    cmd_list,
                    0,
                    stdout=next(status_responses, "runtime: running"),
                    stderr="",
                )
        return subprocess.CompletedProcess(cmd_list, 0, stdout="", stderr="")

    with patch.object(setup_env, "run", side_effect=fake_run):
        assert setup_env._start_gateway(rel_cfg) is True
        setup_env.setup_openclaw_config(rel_cfg)

    commands = [cmd for cmd, _env in captured]
    assert ["openclaw", "gateway", "status"] in commands
    assert ["openclaw", "gateway", "install"] in commands
    assert ["openclaw", "gateway", "start"] in commands
    assert ["openclaw", "gateway", "restart"] in commands
    expected_cfg = os.path.abspath(rel_cfg)
    for _cmd, env in captured:
        _assert_pinned_profile_env(
            env, expected_cfg, "CE_PROFILE_ISO_MARKER", "keep-setup"
        )

    assert os.environ["OPENCLAW_HOME"] == "/stale/openclaw-home"
    assert os.environ["OPENCLAW_PROFILE"] == "staging-profile"


def test_setup_env_run_check_mode_strips_openclaw_profile_in_plugin_doctor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    setup_env = _load_setup_env("setup_env_profile_iso_check")
    monkeypatch.chdir(tmp_path)
    rel_cfg = "./check-iso/openclaw.json"
    _write_openclaw_config(tmp_path / "check-iso" / "openclaw.json")
    claw_eval = _prepare_claw_eval(tmp_path)

    monkeypatch.setenv("OPENCLAW_CONFIG", "/stale/legacy/openclaw.json")
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", "/stale/openclaw.json")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", "/stale/state")
    monkeypatch.setenv("OPENCLAW_HOME", "/stale/openclaw-home")
    monkeypatch.setenv("OPENCLAW_PROFILE", "staging-profile")
    monkeypatch.setenv("CE_PROFILE_ISO_MARKER", "keep-check")

    doctor_calls: list[dict[str, object]] = []

    def fake_subprocess_run(cmd, **kwargs):
        if list(cmd) == ["openclaw", "plugins", "doctor"]:
            doctor_calls.append(dict(kwargs))
            return subprocess.CompletedProcess(
                cmd, 0, stdout="No plugin issues detected.", stderr=""
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with (
        patch.object(setup_env, "CLAW_EVAL_DIR", claw_eval),
        patch.object(setup_env, "CLAW_EVAL_TASKS_DIR", claw_eval / "tasks"),
        patch.object(setup_env, "check_prerequisites", return_value=([], [])),
        patch.object(setup_env, "_scan_missing_fixtures", return_value={}),
        patch.object(setup_env.shutil, "which", return_value="/usr/bin/fake"),
        patch.object(subprocess, "run", side_effect=fake_subprocess_run),
        patch.object(httpx, "get", return_value=SimpleNamespace(status_code=200)),
        patch.object(socket, "socket", _MockPortsFreeSocket),
        patch("importlib.import_module", side_effect=_import_or_stub),
        pytest.raises(SystemExit) as exc_info,
    ):
        setup_env.run_check_mode(config_path=rel_cfg)

    output = capsys.readouterr().out
    assert exc_info.value.code == 0, output
    assert len(doctor_calls) == 1
    _assert_pinned_profile_env(
        doctor_calls[0].get("env"),
        os.path.abspath(rel_cfg),
        "CE_PROFILE_ISO_MARKER",
        "keep-check",
    )
    assert os.environ["OPENCLAW_HOME"] == "/stale/openclaw-home"
    assert os.environ["OPENCLAW_PROFILE"] == "staging-profile"


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell shim test for real subprocess env")
@pytest.mark.parametrize(
    ("home_val", "profile_val"),
    [
        ("/stale/openclaw-home", "staging-profile"),
        ("", ""),
    ],
)
def test_real_posix_shim_observes_stripped_openclaw_home_and_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    home_val: str,
    profile_val: str,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_file = tmp_path / "openclaw_shim.log"
    cfg_path = _write_openclaw_config(tmp_path / "isolated" / "openclaw.json", port=18789)
    task_yaml = _write_task_yaml(tmp_path / "task.yaml", "T009_real_shim")
    expected_cfg = os.path.abspath(cfg_path)
    expected_state = os.path.dirname(expected_cfg)

    shim = bin_dir / "openclaw"
    shim.write_text(
        "#!/bin/sh\n"
        f'if [ "${{OPENCLAW_CONFIG:-}}" != "{expected_cfg}" ]; then\n'
        '  echo "- envcheck [load]: wrong OPENCLAW_CONFIG=${OPENCLAW_CONFIG:-}" >&2\n'
        "  exit 11\n"
        "fi\n"
        f'if [ "${{OPENCLAW_CONFIG_PATH:-}}" != "{expected_cfg}" ]; then\n'
        '  echo "- envcheck [load]: wrong OPENCLAW_CONFIG_PATH=${OPENCLAW_CONFIG_PATH:-}" >&2\n'
        "  exit 12\n"
        "fi\n"
        f'if [ "${{OPENCLAW_STATE_DIR:-}}" != "{expected_state}" ]; then\n'
        '  echo "- envcheck [load]: wrong OPENCLAW_STATE_DIR=${OPENCLAW_STATE_DIR:-}" >&2\n'
        "  exit 13\n"
        "fi\n"
        'if [ -n "${OPENCLAW_HOME+x}" ]; then\n'
        '  echo "- envcheck [load]: leaked OPENCLAW_HOME=${OPENCLAW_HOME}" >&2\n'
        "  exit 14\n"
        "fi\n"
        'if [ -n "${OPENCLAW_PROFILE+x}" ]; then\n'
        '  echo "- envcheck [load]: leaked OPENCLAW_PROFILE=${OPENCLAW_PROFILE}" >&2\n'
        "  exit 15\n"
        "fi\n"
        'if [ "${CE_PROFILE_ISO_MARKER:-}" != "real-shim" ]; then\n'
        '  echo "- envcheck [load]: lost CE_PROFILE_ISO_MARKER" >&2\n'
        "  exit 16\n"
        "fi\n"
        f'printf "%s\\n" "$*" >> "{log_file}"\n'
        'echo "No plugin issues detected."\n'
        "exit 0\n",
        encoding="utf-8",
    )
    shim.chmod(0o755)

    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("OPENCLAW_CONFIG", "/stale/legacy/openclaw.json")
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", "/stale/openclaw.json")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", "/stale/state")
    monkeypatch.setenv("OPENCLAW_HOME", home_val)
    monkeypatch.setenv("OPENCLAW_PROFILE", profile_val)
    monkeypatch.setenv("CE_PROFILE_ISO_MARKER", "real-shim")

    setup_env = _load_setup_env("setup_env_real_shim_profile_iso")

    # 1. ToolInjector: agents add + mcp set + mcp unset
    with patch("ce_runner.tool_injector.init_config_defaults"):
        ToolInjector(cfg_path).configure(str(task_yaml))
    ToolInjector._register_mcp_cli(
        "ce-mock-shim", {"command": "python"}, config_path=cfg_path
    )
    ToolInjector._unregister_mcp_cli("ce-mock-shim", config_path=cfg_path)

    # 2. infra: gateway stop + gateway restart
    with (
        patch.object(infra, "_check_user_bus"),
        patch.object(infra.time, "sleep"),
        patch.object(
            infra.httpx, "get", return_value=SimpleNamespace(status_code=200)
        ),
    ):
        infra.stop_gateway(str(cfg_path))
        assert infra.restart_gateway(str(cfg_path), 18789) is True

    # 3. setup_env._gateway_env -> preflight.check_openclaw_plugins
    assert preflight.check_openclaw_plugins(env=setup_env._gateway_env(cfg_path)) == []

    invocations = log_file.read_text(encoding="utf-8").splitlines()
    assert len(invocations) == 6
    assert invocations[0].startswith("agents add ")
    assert invocations[1].startswith("mcp set ce-mock-shim ")
    assert invocations[2] == "mcp unset ce-mock-shim"
    assert invocations[3] == "gateway stop"
    assert invocations[4] == "gateway restart"
    assert invocations[5] == "plugins doctor"

    assert os.environ["OPENCLAW_HOME"] == home_val
    assert os.environ["OPENCLAW_PROFILE"] == profile_val
