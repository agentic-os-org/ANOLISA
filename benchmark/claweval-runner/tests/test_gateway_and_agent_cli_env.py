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

"""Offline regression tests for OpenClaw env pinning in gateway and agent CLI."""

from __future__ import annotations

import errno
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from ce_runner import agent, batch_runner, infra


def _write_openclaw_config(path: Path, port: int = 18789) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"gateway": {"mode": "local", "port": port}}),
        encoding="utf-8",
    )
    return path


def test_gateway_env_pins_explicit_config_and_clears_openclaw_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    rel_cfg = "./isolated/openclaw.json"
    expected_cfg = os.path.abspath(rel_cfg)
    expected_state = os.path.abspath("./isolated")

    monkeypatch.setenv("OPENCLAW_CONFIG", "/stale/from-env/openclaw.json")
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", "/stale/openclaw.json")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", "/stale/state")
    monkeypatch.setenv("OPENCLAW_HOME", "/stale/home")
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/custom/runtime")
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/custom/bus")
    monkeypatch.setenv("CE_RUNNER_TEST_MARKER", "keep-gateway")

    env = infra._gateway_env(rel_cfg)

    assert env["OPENCLAW_CONFIG"] == expected_cfg
    assert env["OPENCLAW_CONFIG_PATH"] == expected_cfg
    assert env["OPENCLAW_STATE_DIR"] == expected_state
    assert "OPENCLAW_HOME" not in env
    assert env["XDG_RUNTIME_DIR"] == "/custom/runtime"
    assert env["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/custom/bus"
    assert env["CE_RUNNER_TEST_MARKER"] == "keep-gateway"
    # Caller os.environ must never be mutated.
    assert os.environ["OPENCLAW_HOME"] == "/stale/home"
    assert os.environ["OPENCLAW_CONFIG_PATH"] == "/stale/openclaw.json"
    assert os.environ["OPENCLAW_STATE_DIR"] == "/stale/state"


def test_gateway_env_inherits_openclaw_config_env_and_clears_openclaw_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "home"
    expected_cfg = os.path.abspath(fake_home / "custom-gw" / "openclaw.json")
    expected_state = os.path.dirname(expected_cfg)

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("OPENCLAW_CONFIG", "~/custom-gw/openclaw.json")
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", "/stale/openclaw.json")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", "/stale/state")
    monkeypatch.setenv("OPENCLAW_HOME", "/stale/home")
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)

    env = infra._gateway_env()

    uid = os.getuid()
    assert env["OPENCLAW_CONFIG"] == expected_cfg
    assert env["OPENCLAW_CONFIG_PATH"] == expected_cfg
    assert env["OPENCLAW_STATE_DIR"] == expected_state
    assert "OPENCLAW_HOME" not in env
    assert env["XDG_RUNTIME_DIR"] == f"/run/user/{uid}"
    assert env["DBUS_SESSION_BUS_ADDRESS"] == f"unix:path=/run/user/{uid}/bus"
    assert os.environ["OPENCLAW_HOME"] == "/stale/home"


def test_restart_gateway_passes_pinned_env_for_explicit_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    rel_cfg = "./gw-profile/openclaw.json"
    expected_cfg = os.path.abspath(rel_cfg)
    expected_state = os.path.dirname(expected_cfg)
    _write_openclaw_config(Path(expected_cfg), port=18789)

    monkeypatch.setenv("OPENCLAW_CONFIG", "/wrong/openclaw.json")
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", "/stale/openclaw.json")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", "/stale/state")
    monkeypatch.setenv("OPENCLAW_HOME", "/stale/home")
    monkeypatch.setenv("CE_RUNNER_TEST_MARKER", "keep-restart")

    ok = subprocess.CompletedProcess(
        args=["openclaw", "gateway", "restart"],
        returncode=0,
        stdout=b"",
        stderr=b"",
    )
    with (
        patch.object(infra, "_check_user_bus"),
        patch.object(infra.time, "sleep"),
        patch.object(
            infra.httpx, "get", return_value=SimpleNamespace(status_code=200)
        ),
        patch.object(infra.subprocess, "run", return_value=ok) as mock_run,
    ):
        assert infra.restart_gateway(rel_cfg, 18789) is True

    mock_run.assert_called_once()
    assert mock_run.call_args.args[0] == ["openclaw", "gateway", "restart"]
    env = mock_run.call_args.kwargs.get("env")
    assert isinstance(env, dict)
    assert env["OPENCLAW_CONFIG"] == expected_cfg
    assert env["OPENCLAW_CONFIG_PATH"] == expected_cfg
    assert env["OPENCLAW_STATE_DIR"] == expected_state
    assert "OPENCLAW_HOME" not in env
    assert env["CE_RUNNER_TEST_MARKER"] == "keep-restart"
    assert os.environ["OPENCLAW_HOME"] == "/stale/home"


def test_stop_gateway_pins_env_with_explicit_and_inherited_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_dir = tmp_path / "env_profile"
    env_cfg = _write_openclaw_config(env_dir / "openclaw.json")
    explicit_dir = tmp_path / "explicit_profile"
    explicit_cfg = _write_openclaw_config(explicit_dir / "openclaw.json")

    monkeypatch.setenv("OPENCLAW_CONFIG", str(env_cfg))
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", "/stale/openclaw.json")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", "/stale/state")
    monkeypatch.setenv("OPENCLAW_HOME", "/stale/home")
    monkeypatch.setenv("CE_RUNNER_TEST_MARKER", "keep-stop")

    ok = subprocess.CompletedProcess(
        args=["openclaw", "gateway", "stop"],
        returncode=0,
        stdout=b"",
        stderr=b"",
    )
    with (
        patch.object(infra.time, "sleep"),
        patch.object(infra.subprocess, "run", return_value=ok) as mock_run,
    ):
        # 0-arg compatibility inherits OPENCLAW_CONFIG.
        infra.stop_gateway()
        # Explicit config_path overrides OPENCLAW_CONFIG and stale profile vars.
        infra.stop_gateway(str(explicit_cfg))

    assert mock_run.call_count == 2
    env0 = mock_run.call_args_list[0].kwargs.get("env")
    assert isinstance(env0, dict)
    assert env0["OPENCLAW_CONFIG"] == os.path.abspath(env_cfg)
    assert env0["OPENCLAW_CONFIG_PATH"] == os.path.abspath(env_cfg)
    assert env0["OPENCLAW_STATE_DIR"] == os.path.abspath(env_dir)
    assert "OPENCLAW_HOME" not in env0
    assert env0["CE_RUNNER_TEST_MARKER"] == "keep-stop"

    env1 = mock_run.call_args_list[1].kwargs.get("env")
    assert isinstance(env1, dict)
    assert env1["OPENCLAW_CONFIG"] == os.path.abspath(explicit_cfg)
    assert env1["OPENCLAW_CONFIG_PATH"] == os.path.abspath(explicit_cfg)
    assert env1["OPENCLAW_STATE_DIR"] == os.path.abspath(explicit_dir)
    assert "OPENCLAW_HOME" not in env1
    assert env1["CE_RUNNER_TEST_MARKER"] == "keep-stop"
    assert os.environ["OPENCLAW_HOME"] == "/stale/home"


def test_batch_runner_chunk_cleanup_forwards_openclaw_config_to_stop_gateway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "home"
    expected_cfg = os.path.abspath(fake_home / "batch-iso" / "openclaw.json")
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("OPENCLAW_CONFIG", "~/batch-iso/openclaw.json")

    tasks_dir = tmp_path / "tasks"
    task_dir = tasks_dir / "T001_demo"
    task_dir.mkdir(parents=True)
    (task_dir / "task.yaml").write_text(
        "task_id: T001_demo\nprompt:\n  text: hi\n", encoding="utf-8"
    )
    trace_dir = tmp_path / "trace_out"
    trace_dir.mkdir()

    stop_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def record_stop(*args: object, **kwargs: object) -> None:
        stop_calls.append((args, kwargs))

    monkeypatch.setattr(batch_runner, "make_trace_dir", lambda _p: str(trace_dir))
    monkeypatch.setattr(batch_runner, "check_gateway", lambda _cp: 18789)
    monkeypatch.setattr(batch_runner, "ensure_user_session_persistent", lambda: None)
    monkeypatch.setattr(batch_runner, "find_missing_fixtures", lambda _d: {})
    monkeypatch.setattr(batch_runner, "restart_gateway", lambda *_a, **_kw: True)
    monkeypatch.setattr(batch_runner, "stop_gateway", record_stop)
    monkeypatch.setattr(batch_runner, "cleanup_mock_services", lambda: 0)
    monkeypatch.setattr(batch_runner, "kill_mcp_bridges", lambda *_a, **_kw: 0)
    monkeypatch.setattr(batch_runner, "cleanup_parallel_workers", lambda *_a, **_kw: None)
    monkeypatch.setattr(batch_runner, "reap_orphan_agent_processes", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        batch_runner, "setup_parallel_workers", lambda *_a, **_kw: {"task_slots": {}}
    )
    monkeypatch.setattr(batch_runner.time, "sleep", lambda _s: None)
    monkeypatch.setattr(
        batch_runner,
        "atexit",
        SimpleNamespace(register=lambda _fn: None, unregister=lambda _fn: None),
    )

    args = SimpleNamespace(
        tasks_dir=str(tasks_dir),
        tag=None,
        range=None,
        filter=None,
        prefix=None,
        parallel=1,
        grade_parallel=1,
        chunk_size=1,
        config=None,
        timeout=30,
        trials=1,
        sandbox_image=None,
        tasks_file=None,
        tasks_string=None,
        dry_run=False,
        resume_from=None,
        retry_failed=False,
        trace_prefix="openclaw",
        skip_preflight=True,
    )
    creds = {
        "api_key": "k",
        "base_url": "http://127.0.0.1:9999/v1",
        "model": "m",
        "model_id": "m",
    }
    monkeypatch.setenv("JUDGE_API_KEY", "k")
    monkeypatch.setenv("MODEL_API_KEY", "k")

    batch_runner.run_batch(
        args,
        get_judge_config=lambda _c: creds,
        get_model_config=lambda _c: creds,
        get_user_agent_config=lambda _c: {},
        discover_tasks=lambda *_a, **_kw: [str(task_dir)],
    )

    assert stop_calls == [((expected_cfg,), {})]


def test_agent_cli_normal_path_pins_openclaw_env_and_clears_openclaw_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    rel_cfg = "./agent-iso/openclaw.json"
    expected_cfg = os.path.abspath(rel_cfg)
    expected_state = os.path.dirname(expected_cfg)

    monkeypatch.setenv("OPENCLAW_CONFIG", rel_cfg)
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", "/stale/openclaw.json")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", "/stale/state")
    monkeypatch.setenv("OPENCLAW_HOME", "/stale/home")
    monkeypatch.setenv("CE_RUNNER_TEST_MARKER", "keep-agent")

    captured: list[dict[str, str] | None] = []
    fake_proc = SimpleNamespace(returncode=0)

    def fake_popen(cmd, **kwargs):
        captured.append(kwargs.get("env"))
        return fake_proc

    result_path = str(tmp_path / "result.json")
    err_log = str(tmp_path / "agent.err")
    monkeypatch.setattr(agent.subprocess, "Popen", fake_popen)

    with agent._agent_cli("sess-1", "hello", 30, "claweval-t1", result_path, err_log) as proc:
        assert proc is fake_proc

    assert len(captured) == 1
    env = captured[0]
    assert isinstance(env, dict)
    assert env["OPENCLAW_CONFIG"] == expected_cfg
    assert env["OPENCLAW_CONFIG_PATH"] == expected_cfg
    assert env["OPENCLAW_STATE_DIR"] == expected_state
    assert "OPENCLAW_HOME" not in env
    assert env["CE_RUNNER_TEST_MARKER"] == "keep-agent"
    assert os.environ["OPENCLAW_HOME"] == "/stale/home"


@pytest.mark.parametrize("use_pinned_entry", [False, True])
def test_agent_cli_e2big_fallback_pins_openclaw_env_and_clears_openclaw_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, use_pinned_entry: bool
) -> None:
    fake_home = tmp_path / "home"
    expected_cfg = os.path.abspath(fake_home / "agent-e2big" / "openclaw.json")
    expected_state = os.path.dirname(expected_cfg)

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("OPENCLAW_CONFIG", "~/agent-e2big/openclaw.json")
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", "/stale/openclaw.json")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", "/stale/state")
    monkeypatch.setenv("OPENCLAW_HOME", "/stale/home")
    monkeypatch.setenv("CE_RUNNER_TEST_MARKER", "keep-e2big")

    pinned_entry = tmp_path / "openclaw.mjs" if use_pinned_entry else None
    monkeypatch.setattr(agent, "_pinned_cli_entry", lambda: pinned_entry)

    captured: list[tuple[list[str], dict[str, str] | None]] = []
    fake_proc = SimpleNamespace(returncode=0)

    def fake_popen(cmd, **kwargs):
        captured.append((list(cmd), kwargs.get("env")))
        if len(captured) == 1:
            raise OSError(errno.E2BIG, "Argument list too long")
        return fake_proc

    result_path = str(tmp_path / "result.json")
    err_log = str(tmp_path / "agent.err")
    monkeypatch.setattr(agent.subprocess, "Popen", fake_popen)

    with agent._agent_cli("sess-e2big", "long prompt", 30, None, result_path, err_log) as proc:
        assert proc is fake_proc

    assert len(captured) == 2
    assert captured[0][0][0] == "openclaw"
    if use_pinned_entry:
        assert captured[1][0][0] == "node"
    else:
        assert "--message-file" in captured[1][0]

    for _cmd, env in captured:
        assert isinstance(env, dict)
        assert env["OPENCLAW_CONFIG"] == expected_cfg
        assert env["OPENCLAW_CONFIG_PATH"] == expected_cfg
        assert env["OPENCLAW_STATE_DIR"] == expected_state
        assert "OPENCLAW_HOME" not in env
        assert env["CE_RUNNER_TEST_MARKER"] == "keep-e2big"
    assert os.environ["OPENCLAW_HOME"] == "/stale/home"


def test_agent_cli_env_respects_module_override_and_default_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "home"
    default_cfg = os.path.abspath(fake_home / ".openclaw" / "openclaw.json")
    override_cfg = os.path.abspath(tmp_path / "override" / "openclaw.json")

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("OPENCLAW_CONFIG", raising=False)
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", "/stale/openclaw.json")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", "/stale/state")
    monkeypatch.setenv("OPENCLAW_HOME", "/stale/home")

    env_default = agent._agent_cli_env()
    assert env_default["OPENCLAW_CONFIG"] == default_cfg
    assert env_default["OPENCLAW_CONFIG_PATH"] == default_cfg
    assert env_default["OPENCLAW_STATE_DIR"] == os.path.dirname(default_cfg)
    assert "OPENCLAW_HOME" not in env_default

    monkeypatch.setattr(agent, "OPENCLAW_CONFIG", override_cfg)
    env_override = agent._agent_cli_env()
    assert env_override["OPENCLAW_CONFIG"] == override_cfg
    assert env_override["OPENCLAW_CONFIG_PATH"] == override_cfg
    assert env_override["OPENCLAW_STATE_DIR"] == os.path.dirname(override_cfg)
    assert "OPENCLAW_HOME" not in env_override
    assert os.environ["OPENCLAW_HOME"] == "/stale/home"
