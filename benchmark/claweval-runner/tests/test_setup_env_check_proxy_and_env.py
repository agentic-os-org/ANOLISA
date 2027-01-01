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

"""Regression tests for setup_env --check proxy bypass and OpenClaw env pinning."""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import socket
import subprocess
import sys
import threading
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import MappingProxyType, ModuleType, SimpleNamespace
from typing import Self
from unittest.mock import patch

import httpx
import pytest

RUNNER_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = RUNNER_ROOT / "src"
SETUP_ENV_SCRIPT = RUNNER_ROOT / "scripts" / "setup_env.py"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from ce_runner import preflight  # noqa: E402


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
                    "port": port,
                    "auth": {"token": "fixture-token"},
                    "http": {"endpoints": {"chatCompletions": {"enabled": True}}},
                },
                "agents": {"list": []},
                "mcp": {"servers": {}},
            }
        ),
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


_REAL_SOCKET = socket.socket
_REAL_IMPORT_MODULE = importlib.import_module


_CHECKED_MODULES = frozenset(
    {"yaml", "httpx", "fastapi", "uvicorn", "docker", "openai", "mcp", "pydantic"}
)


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


class _LocalHealthServer:
    """Minimal loopback HTTP server responding 200 OK to GET /health."""

    def __init__(self) -> None:
        self.received: list[tuple[str, str]] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                owner.received.append(("GET", self.path))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, fmt: str, *args: object) -> None:
                pass

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        )

    @property
    def port(self) -> int:
        return int(self._httpd.server_address[1])

    def __enter__(self) -> Self:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)


def _unused_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_gateway_env_absolutizes_relative_config_pins_state_dir_and_clears_openclaw_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup_env = _load_setup_env("setup_env_gateway_env_rel")
    monkeypatch.chdir(tmp_path)
    rel_cfg = "./custom/openclaw.json"
    _write_openclaw_config(tmp_path / "custom" / "openclaw.json")

    monkeypatch.setenv("OPENCLAW_CONFIG", "/stale/legacy/openclaw.json")
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", "/stale/openclaw.json")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", "/stale/state")
    monkeypatch.setenv("OPENCLAW_HOME", "/stale/openclaw-home")
    monkeypatch.setenv("CE_SETUP_TEST_MARKER", "preserve-me")

    env = setup_env._gateway_env(rel_cfg)

    expected_cfg = os.path.abspath(rel_cfg)
    expected_state = os.path.dirname(expected_cfg)
    assert os.path.isabs(env["OPENCLAW_CONFIG"])
    assert os.path.isabs(env["OPENCLAW_CONFIG_PATH"])
    assert os.path.isabs(env["OPENCLAW_STATE_DIR"])
    assert env["OPENCLAW_CONFIG"] == expected_cfg
    assert env["OPENCLAW_CONFIG_PATH"] == expected_cfg
    assert env["OPENCLAW_STATE_DIR"] == expected_state
    assert "OPENCLAW_HOME" not in env
    assert env["CE_SETUP_TEST_MARKER"] == "preserve-me"

    # Parent process environment must remain untouched.
    assert os.environ["OPENCLAW_CONFIG"] == "/stale/legacy/openclaw.json"
    assert os.environ["OPENCLAW_CONFIG_PATH"] == "/stale/openclaw.json"
    assert os.environ["OPENCLAW_STATE_DIR"] == "/stale/state"
    assert os.environ["OPENCLAW_HOME"] == "/stale/openclaw-home"


def test_gateway_env_env_var_and_default_home_pin_state_dir_and_clear_openclaw_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup_env = _load_setup_env("setup_env_gateway_env_defaults")
    monkeypatch.chdir(tmp_path)

    # Case 1: relative OPENCLAW_CONFIG env var
    _write_openclaw_config(tmp_path / "env-profile" / "openclaw.json")
    monkeypatch.setenv("OPENCLAW_CONFIG", "./env-profile/openclaw.json")
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", "/stale/path.json")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", "/stale/state")
    monkeypatch.setenv("OPENCLAW_HOME", "/stale/home")

    env_from_var = setup_env._gateway_env()
    expected_env_cfg = os.path.abspath("./env-profile/openclaw.json")
    assert env_from_var["OPENCLAW_CONFIG"] == expected_env_cfg
    assert env_from_var["OPENCLAW_CONFIG_PATH"] == expected_env_cfg
    assert env_from_var["OPENCLAW_STATE_DIR"] == os.path.dirname(expected_env_cfg)
    assert "OPENCLAW_HOME" not in env_from_var
    assert os.environ["OPENCLAW_HOME"] == "/stale/home"

    # Case 2: default ~/.openclaw/openclaw.json
    fake_home = tmp_path / "home"
    default_cfg = _write_openclaw_config(fake_home / ".openclaw" / "openclaw.json")
    monkeypatch.delenv("OPENCLAW_CONFIG", raising=False)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))

    env_default = setup_env._gateway_env()
    expected_default_cfg = os.path.abspath(default_cfg)
    assert env_default["OPENCLAW_CONFIG"] == expected_default_cfg
    assert env_default["OPENCLAW_CONFIG_PATH"] == expected_default_cfg
    assert env_default["OPENCLAW_STATE_DIR"] == os.path.dirname(expected_default_cfg)
    assert "OPENCLAW_HOME" not in env_default
    assert os.environ["OPENCLAW_HOME"] == "/stale/home"


def test_check_openclaw_plugins_pins_default_env_and_forwards_explicit_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ok = subprocess.CompletedProcess(
        ["openclaw", "plugins", "doctor"], 0, stdout="No plugin issues detected.", stderr=""
    )
    cfg_path = tmp_path / "default-profile" / "openclaw.json"
    expected_cfg = os.path.abspath(cfg_path)
    monkeypatch.setenv("OPENCLAW_CONFIG", str(cfg_path))
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", "/stale/openclaw.json")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", "/stale/state")
    monkeypatch.setenv("OPENCLAW_HOME", "/stale/home")
    monkeypatch.setenv("OPENCLAW_PROFILE", "stale-profile")

    # Default call (env=None): pins resolved OpenClaw config/state and strips profile overrides.
    with patch.object(preflight.subprocess, "run", return_value=ok) as mock_default:
        assert preflight.check_openclaw_plugins() == []
    mock_default.assert_called_once()
    default_env = mock_default.call_args.kwargs["env"]
    assert type(default_env) is dict
    assert default_env["OPENCLAW_CONFIG"] == expected_cfg
    assert default_env["OPENCLAW_CONFIG_PATH"] == expected_cfg
    assert default_env["OPENCLAW_STATE_DIR"] == os.path.dirname(expected_cfg)
    assert "OPENCLAW_HOME" not in default_env
    assert "OPENCLAW_PROFILE" not in default_env

    # Explicit Mapping env: forwards a fresh dict copy without mutating caller mapping.
    caller_env = MappingProxyType(
        {
            "PATH": "/usr/bin",
            "OPENCLAW_CONFIG": "/tmp/custom/openclaw.json",
            "OPENCLAW_CONFIG_PATH": "/tmp/custom/openclaw.json",
            "OPENCLAW_STATE_DIR": "/tmp/custom",
        }
    )
    with patch.object(preflight.subprocess, "run", return_value=ok) as mock_with_env:
        assert preflight.check_openclaw_plugins(env=caller_env) == []
    mock_with_env.assert_called_once()
    passed_env = mock_with_env.call_args.kwargs["env"]
    assert type(passed_env) is dict
    assert passed_env == dict(caller_env)


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell shim test for real subprocess env")
def test_check_openclaw_plugins_real_shim_observes_pinned_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    profile_dir = tmp_path / "isolated"
    cfg_path = _write_openclaw_config(profile_dir / "openclaw.json")
    expected_cfg = os.path.abspath(cfg_path)
    expected_state = os.path.dirname(expected_cfg)

    shim = bin_dir / "openclaw"
    shim.write_text(
        "#!/bin/sh\n"
        f'if [ "${{OPENCLAW_CONFIG_PATH:-}}" != "{expected_cfg}" ]; then\n'
        '  echo "- envcheck [load]: wrong OPENCLAW_CONFIG_PATH=${OPENCLAW_CONFIG_PATH:-}"\n'
        "  exit 0\n"
        "fi\n"
        f'if [ "${{OPENCLAW_STATE_DIR:-}}" != "{expected_state}" ]; then\n'
        '  echo "- envcheck [load]: wrong OPENCLAW_STATE_DIR=${OPENCLAW_STATE_DIR:-}"\n'
        "  exit 0\n"
        "fi\n"
        'if [ -n "${OPENCLAW_HOME+x}" ]; then\n'
        '  echo "- envcheck [load]: leaked OPENCLAW_HOME=${OPENCLAW_HOME}"\n'
        "  exit 0\n"
        "fi\n"
        'echo "No plugin issues detected."\n'
        "exit 0\n",
        encoding="utf-8",
    )
    shim.chmod(0o755)

    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", "/stale/openclaw.json")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", "/stale/state")
    monkeypatch.setenv("OPENCLAW_HOME", "/stale/home")

    setup_env = _load_setup_env("setup_env_real_shim_env")
    pinned = setup_env._gateway_env(cfg_path)
    assert preflight.check_openclaw_plugins(env=pinned) == []
    assert os.environ["OPENCLAW_HOME"] == "/stale/home"


def test_run_check_mode_propagates_pinned_config_env_to_check_openclaw_plugins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    setup_env = _load_setup_env("setup_env_check_plugin_env")
    monkeypatch.chdir(tmp_path)
    rel_cfg = "./isolated/openclaw.json"
    _write_openclaw_config(tmp_path / "isolated" / "openclaw.json")
    claw_eval = _prepare_claw_eval(tmp_path)

    monkeypatch.setenv("OPENCLAW_CONFIG", "/stale/legacy/openclaw.json")
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", "/stale/openclaw.json")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", "/stale/state")
    monkeypatch.setenv("OPENCLAW_HOME", "/stale/home")

    doctor_calls: list[dict[str, object]] = []

    def fake_preflight_run(cmd, **kwargs):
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
        patch.object(subprocess, "run", side_effect=fake_preflight_run),
        patch.object(httpx, "get", return_value=SimpleNamespace(status_code=200)),
        patch.object(socket, "socket", _MockPortsFreeSocket),
        patch("importlib.import_module", side_effect=_import_or_stub),
        pytest.raises(SystemExit) as exc_info,
    ):
        setup_env.run_check_mode(config_path=rel_cfg)

    output = capsys.readouterr().out
    assert exc_info.value.code == 0, output
    assert len(doctor_calls) == 1
    env = doctor_calls[0].get("env")
    assert isinstance(env, dict)
    expected_cfg = os.path.abspath(rel_cfg)
    assert env["OPENCLAW_CONFIG"] == expected_cfg
    assert env["OPENCLAW_CONFIG_PATH"] == expected_cfg
    assert env["OPENCLAW_STATE_DIR"] == os.path.dirname(expected_cfg)
    assert "OPENCLAW_HOME" not in env
    assert os.environ["OPENCLAW_HOME"] == "/stale/home"
    assert os.environ["OPENCLAW_STATE_DIR"] == "/stale/state"


@pytest.mark.parametrize(
    ("proxy_var", "proxy_kind"),
    [
        ("ALL_PROXY", "socks5"),
        ("HTTP_PROXY", "dead_http"),
        ("ALL_PROXY", "dead_http"),
    ],
)
def test_run_check_mode_localhost_health_bypasses_ambient_proxies(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    proxy_var: str,
    proxy_kind: str,
) -> None:
    setup_env = _load_setup_env(f"setup_env_proxy_{proxy_var}_{proxy_kind}")
    claw_eval = _prepare_claw_eval(tmp_path)

    with _LocalHealthServer() as server:
        cfg = _write_openclaw_config(tmp_path / "openclaw.json", port=server.port)
        proxy_url = (
            "socks5://127.0.0.1:1080"
            if proxy_kind == "socks5"
            else f"http://127.0.0.1:{_unused_loopback_port()}"
        )
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
            val = proxy_url if key == proxy_var else ""
            monkeypatch.setenv(key, val)
            monkeypatch.setenv(key.lower(), val)

        with (
            patch.object(setup_env, "CLAW_EVAL_DIR", claw_eval),
            patch.object(setup_env, "CLAW_EVAL_TASKS_DIR", claw_eval / "tasks"),
            patch.object(setup_env, "check_prerequisites", return_value=([], [])),
            patch.object(setup_env, "_scan_missing_fixtures", return_value={}),
            patch.object(setup_env.shutil, "which", return_value="/usr/bin/fake"),
            patch.object(preflight, "check_openclaw_plugins", return_value=[]),
            patch.object(preflight, "check_docker", return_value=[]),
            patch.object(
                setup_env.subprocess,
                "run",
                return_value=subprocess.CompletedProcess([], 0, stdout="", stderr=""),
            ),
            patch.object(socket, "socket", _MockPortsFreeSocket),
            patch("importlib.import_module", side_effect=_import_or_stub),
            pytest.raises(SystemExit) as exc_info,
        ):
            setup_env.run_check_mode(config_path=cfg)

        output = capsys.readouterr().out
        assert exc_info.value.code == 0, output
        assert f"Gateway healthy (port {server.port})" in output
        assert server.received == [("GET", "/health")]


def test_run_check_mode_localhost_health_bypasses_socks_proxy_without_ce_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Stand-alone setup_env --check before ce_runner is importable must still bypass proxies."""
    setup_env = _load_setup_env("setup_env_proxy_no_ce_runner")
    claw_eval = _prepare_claw_eval(tmp_path)

    with _LocalHealthServer() as server:
        cfg = _write_openclaw_config(tmp_path / "openclaw.json", port=server.port)
        for key in ("ALL_PROXY", "all_proxy"):
            monkeypatch.setenv(key, "socks5://127.0.0.1:1080")
        for key in ("NO_PROXY", "no_proxy"):
            monkeypatch.setenv(key, "")

        with (
            patch.object(setup_env, "CLAW_EVAL_DIR", claw_eval),
            patch.object(setup_env, "CLAW_EVAL_TASKS_DIR", claw_eval / "tasks"),
            patch.object(setup_env, "check_prerequisites", return_value=([], [])),
            patch.object(setup_env, "_scan_missing_fixtures", return_value={}),
            patch.object(setup_env.shutil, "which", return_value="/usr/bin/fake"),
            patch.dict(
                sys.modules,
                {"ce_runner": None, "ce_runner.preflight": None},
            ),
            patch.object(
                setup_env.subprocess,
                "run",
                return_value=subprocess.CompletedProcess([], 0, stdout="", stderr=""),
            ),
            patch.object(socket, "socket", _MockPortsFreeSocket),
            patch("importlib.import_module", side_effect=_import_or_stub),
            pytest.raises(SystemExit) as exc_info,
        ):
            setup_env.run_check_mode(config_path=cfg)

        output = capsys.readouterr().out
        assert exc_info.value.code == 0, output
        assert f"Gateway healthy (port {server.port})" in output
        assert server.received == [("GET", "/health")]


def test_run_check_mode_supports_both_zero_arg_and_env_accepting_plugin_check_mocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    setup_env = _load_setup_env("setup_env_plugin_mock_compat")
    cfg = _write_openclaw_config(tmp_path / "custom" / "openclaw.json")
    claw_eval = _prepare_claw_eval(tmp_path)
    monkeypatch.setenv("OPENCLAW_HOME", "/stale/home")

    # 1. Zero-arg monkeypatch (like `list` in test_setup_env_check_config_hints.py)
    fake_preflight_zero = types.ModuleType("ce_runner.preflight")
    fake_preflight_zero.check_openclaw_plugins = list
    fake_preflight_zero.check_docker = list
    fake_ce_zero = types.ModuleType("ce_runner")
    fake_ce_zero.preflight = fake_preflight_zero

    with (
        patch.object(setup_env, "CLAW_EVAL_DIR", claw_eval),
        patch.object(setup_env, "CLAW_EVAL_TASKS_DIR", claw_eval / "tasks"),
        patch.object(setup_env, "check_prerequisites", return_value=([], [])),
        patch.object(setup_env, "_scan_missing_fixtures", return_value={}),
        patch.object(setup_env.shutil, "which", return_value="/usr/bin/fake"),
        patch.dict(
            sys.modules,
            {"ce_runner": fake_ce_zero, "ce_runner.preflight": fake_preflight_zero},
        ),
        patch.object(
            setup_env.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 0, stdout="", stderr=""),
        ),
        patch.object(httpx, "get", return_value=SimpleNamespace(status_code=200)),
        patch.object(socket, "socket", _MockPortsFreeSocket),
        patch("importlib.import_module", side_effect=_import_or_stub),
        pytest.raises(SystemExit) as exc_zero,
    ):
        setup_env.run_check_mode(config_path=cfg)
    assert exc_zero.value.code == 0, capsys.readouterr().out

    # 2. Keyword-accepting monkeypatch receives the pinned env dict
    captured_envs: list[dict[str, str] | None] = []

    def capture_plugins(env=None):
        captured_envs.append(env)
        return []

    fake_preflight_env = types.ModuleType("ce_runner.preflight")
    fake_preflight_env.check_openclaw_plugins = capture_plugins
    fake_preflight_env.check_docker = list
    fake_ce_env = types.ModuleType("ce_runner")
    fake_ce_env.preflight = fake_preflight_env

    with (
        patch.object(setup_env, "CLAW_EVAL_DIR", claw_eval),
        patch.object(setup_env, "CLAW_EVAL_TASKS_DIR", claw_eval / "tasks"),
        patch.object(setup_env, "check_prerequisites", return_value=([], [])),
        patch.object(setup_env, "_scan_missing_fixtures", return_value={}),
        patch.object(setup_env.shutil, "which", return_value="/usr/bin/fake"),
        patch.dict(
            sys.modules,
            {"ce_runner": fake_ce_env, "ce_runner.preflight": fake_preflight_env},
        ),
        patch.object(
            setup_env.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 0, stdout="", stderr=""),
        ),
        patch.object(httpx, "get", return_value=SimpleNamespace(status_code=200)),
        patch.object(socket, "socket", _MockPortsFreeSocket),
        patch("importlib.import_module", side_effect=_import_or_stub),
        pytest.raises(SystemExit) as exc_env,
    ):
        setup_env.run_check_mode(config_path=cfg)
    assert exc_env.value.code == 0, capsys.readouterr().out
    assert len(captured_envs) == 1
    env = captured_envs[0]
    assert isinstance(env, dict)
    assert env["OPENCLAW_CONFIG"] == os.path.abspath(cfg)
    assert env["OPENCLAW_CONFIG_PATH"] == os.path.abspath(cfg)
    assert env["OPENCLAW_STATE_DIR"] == os.path.dirname(os.path.abspath(cfg))
    assert "OPENCLAW_HOME" not in env
