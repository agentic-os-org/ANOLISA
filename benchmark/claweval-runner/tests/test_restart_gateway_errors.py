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

"""Offline regression tests for subprocess/OS error handling in restart_gateway."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from ce_runner import batch_runner, infra


class _CustomSubprocessError(subprocess.SubprocessError):
    """Distinct SubprocessError subclass to verify base-class catching."""


def _write_local_gateway_config(tmp_path: Path) -> Path:
    cfg = tmp_path / "openclaw.json"
    cfg.write_text('{"gateway": {"mode": "local"}}', encoding="utf-8")
    return cfg


class TestRestartGatewaySubprocessErrors:
    """restart_gateway() logs [ERROR] and returns False on subprocess/OS errors."""

    @pytest.mark.parametrize(
        ("exc", "expected_stderr", "expected_stdout"),
        [
            (
                subprocess.TimeoutExpired(
                    cmd=["openclaw", "gateway", "restart"], timeout=30
                ),
                None,
                None,
            ),
            (
                subprocess.TimeoutExpired(
                    cmd=["openclaw", "gateway", "restart"],
                    timeout=30,
                    output=b"restarting service...\n",
                    stderr=b"dbus call timed out\n",
                ),
                "dbus call timed out",
                "restarting service...",
            ),
            (
                subprocess.TimeoutExpired(
                    cmd=["openclaw", "gateway", "restart"],
                    timeout=15,
                    output="partial stdout\n",
                    stderr="partial stderr\n",
                ),
                "partial stderr",
                "partial stdout",
            ),
        ],
    )
    def test_timeout_expired_returns_false_logs_error_and_skips_health_poll(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        exc: subprocess.TimeoutExpired,
        expected_stderr: str | None,
        expected_stdout: str | None,
    ) -> None:
        cfg = _write_local_gateway_config(tmp_path)
        logs: list[str] = []
        sleep_mock = Mock()
        health_mock = Mock(return_value=SimpleNamespace(status_code=200))

        monkeypatch.setattr(infra, "_gateway_env", lambda *_a, **_kw: {})
        monkeypatch.setattr(infra, "_check_user_bus", lambda _env: None)
        monkeypatch.setattr(infra, "log", logs.append)
        monkeypatch.setattr(infra.time, "sleep", sleep_mock)
        monkeypatch.setattr(infra.httpx, "get", health_mock)
        monkeypatch.setattr(infra.subprocess, "run", Mock(side_effect=exc))

        assert infra.restart_gateway(str(cfg), 18789) is False

        assert any(
            "[ERROR]" in msg
            and f"timed out after {exc.timeout}s" in msg
            for msg in logs
        ), f"expected timeout [ERROR] log, got: {logs!r}"
        if expected_stderr is not None:
            assert any(
                "[ERROR]" in msg and expected_stderr in msg for msg in logs
            ), f"expected stderr [ERROR] log, got: {logs!r}"
        else:
            assert not any("gateway restart stderr:" in msg for msg in logs)
        if expected_stdout is not None:
            assert any(
                "[ERROR]" in msg and expected_stdout in msg for msg in logs
            ), f"expected stdout [ERROR] log, got: {logs!r}"
        else:
            assert not any("gateway restart stdout:" in msg for msg in logs)
        sleep_mock.assert_not_called()
        health_mock.assert_not_called()

    @pytest.mark.parametrize(
        ("exc", "expected_detail"),
        [
            (FileNotFoundError("openclaw not found"), "openclaw not found"),
            (PermissionError("permission denied"), "permission denied"),
            (OSError("exec format error"), "exec format error"),
        ],
    )
    def test_os_error_returns_false_logs_error_and_skips_health_poll(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        exc: OSError,
        expected_detail: str,
    ) -> None:
        cfg = _write_local_gateway_config(tmp_path)
        logs: list[str] = []
        sleep_mock = Mock()
        health_mock = Mock(return_value=SimpleNamespace(status_code=200))

        monkeypatch.setattr(infra, "_gateway_env", lambda *_a, **_kw: {})
        monkeypatch.setattr(infra, "_check_user_bus", lambda _env: None)
        monkeypatch.setattr(infra, "log", logs.append)
        monkeypatch.setattr(infra.time, "sleep", sleep_mock)
        monkeypatch.setattr(infra.httpx, "get", health_mock)
        monkeypatch.setattr(infra.subprocess, "run", Mock(side_effect=exc))

        assert infra.restart_gateway(str(cfg), 18789) is False

        assert any(
            "[ERROR]" in msg
            and "gateway restart failed:" in msg
            and expected_detail in msg
            for msg in logs
        ), f"expected OSError [ERROR] log, got: {logs!r}"
        sleep_mock.assert_not_called()
        health_mock.assert_not_called()

    @pytest.mark.parametrize(
        ("exc", "expected_detail"),
        [
            (_CustomSubprocessError("pipe setup failed"), "pipe setup failed"),
            (subprocess.SubprocessError("generic subprocess error"), "generic subprocess error"),
            (
                subprocess.CalledProcessError(1, ["openclaw", "gateway", "restart"]),
                "returned non-zero exit status 1",
            ),
        ],
    )
    def test_subprocess_error_returns_false_logs_error_and_skips_health_poll(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        exc: subprocess.SubprocessError,
        expected_detail: str,
    ) -> None:
        cfg = _write_local_gateway_config(tmp_path)
        logs: list[str] = []
        sleep_mock = Mock()
        health_mock = Mock(return_value=SimpleNamespace(status_code=200))

        monkeypatch.setattr(infra, "_gateway_env", lambda *_a, **_kw: {})
        monkeypatch.setattr(infra, "_check_user_bus", lambda _env: None)
        monkeypatch.setattr(infra, "log", logs.append)
        monkeypatch.setattr(infra.time, "sleep", sleep_mock)
        monkeypatch.setattr(infra.httpx, "get", health_mock)
        monkeypatch.setattr(infra.subprocess, "run", Mock(side_effect=exc))

        assert infra.restart_gateway(str(cfg), 18789) is False

        assert any(
            "[ERROR]" in msg
            and "gateway restart failed:" in msg
            and expected_detail in msg
            for msg in logs
        ), f"expected SubprocessError [ERROR] log, got: {logs!r}"
        sleep_mock.assert_not_called()
        health_mock.assert_not_called()

    def test_happy_path_polls_health_and_returns_true(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg = _write_local_gateway_config(tmp_path)
        sleep_mock = Mock()
        health_mock = Mock(return_value=SimpleNamespace(status_code=200))

        monkeypatch.setattr(infra, "_gateway_env", lambda *_a, **_kw: {})
        monkeypatch.setattr(infra, "_check_user_bus", lambda _env: None)
        monkeypatch.setattr(infra.time, "sleep", sleep_mock)
        monkeypatch.setattr(infra.httpx, "get", health_mock)
        monkeypatch.setattr(
            infra.subprocess,
            "run",
            Mock(
                return_value=subprocess.CompletedProcess(
                    args=["openclaw", "gateway", "restart"],
                    returncode=0,
                    stdout=b"restarted\n",
                    stderr=b"",
                )
            ),
        )

        assert infra.restart_gateway(str(cfg), 18789) is True
        health_mock.assert_called_once_with(
            "http://127.0.0.1:18789/health", timeout=3, trust_env=False
        )

    def test_nonzero_exit_fails_fast_and_logs_stderr_and_stdout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg = _write_local_gateway_config(tmp_path)
        logs: list[str] = []
        sleep_mock = Mock()
        health_mock = Mock(return_value=SimpleNamespace(status_code=200))

        monkeypatch.setattr(infra, "_gateway_env", lambda *_a, **_kw: {})
        monkeypatch.setattr(infra, "_check_user_bus", lambda _env: None)
        monkeypatch.setattr(infra, "log", logs.append)
        monkeypatch.setattr(infra.time, "sleep", sleep_mock)
        monkeypatch.setattr(infra.httpx, "get", health_mock)
        monkeypatch.setattr(
            infra.subprocess,
            "run",
            Mock(
                return_value=subprocess.CompletedProcess(
                    args=["openclaw", "gateway", "restart"],
                    returncode=1,
                    stdout=b"restart stdout detail\n",
                    stderr=b"systemctl restart failed\n",
                )
            ),
        )

        assert infra.restart_gateway(str(cfg), 18789) is False
        assert any(
            "[ERROR]" in msg
            and "exited with code 1" in msg
            and "systemctl restart failed" in msg
            for msg in logs
        )
        assert any(
            "[ERROR]" in msg and "restart stdout detail" in msg for msg in logs
        )
        sleep_mock.assert_not_called()
        health_mock.assert_not_called()


def _setup_offline_batch_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Path, Path, Path, SimpleNamespace, list[str], Mock]:
    """Wire a minimal offline batch_runner harness that exercises real restart_gateway."""
    from ce_runner import sandbox_helpers

    tasks_dir = tmp_path / "tasks"
    task_dir = tasks_dir / "T001_demo"
    task_dir.mkdir(parents=True)
    (task_dir / "task.yaml").write_text(
        "task_id: T001\ntask_name: Demo\n", encoding="utf-8"
    )
    (task_dir / "grader.py").write_text("# dummy\n", encoding="utf-8")

    cfg = _write_local_gateway_config(tmp_path)
    traces = tmp_path / "traces"
    traces.mkdir()

    monkeypatch.setenv("OPENCLAW_CONFIG", str(cfg))
    monkeypatch.setattr(
        batch_runner, "OPENCLAW_CONFIG", batch_runner._INITIAL_OPENCLAW_CONFIG
    )
    monkeypatch.setattr(infra, "OPENCLAW_CONFIG", infra._INITIAL_OPENCLAW_CONFIG)

    logs: list[str] = []
    monkeypatch.setattr(infra, "log", logs.append)
    monkeypatch.setattr(batch_runner, "log", logs.append)

    monkeypatch.setattr(infra, "_gateway_env", lambda *_a, **_kw: {})
    monkeypatch.setattr(infra, "_check_user_bus", lambda _env: None)
    monkeypatch.setattr(infra.time, "sleep", lambda _s: None)
    monkeypatch.setattr(batch_runner.time, "sleep", lambda _s: None)

    health_mock = Mock(return_value=SimpleNamespace(status_code=200))
    monkeypatch.setattr(infra.httpx, "get", health_mock)

    slots = {
        str(task_dir / "task.yaml"): dict(
            task_id="T001",
            agent_id="claweval-T001",
            port_offset=0,
            sandbox_host_port=0,
            sandbox_runner=MagicMock(),
            task_def=SimpleNamespace(),
            sandbox_url="unused",
        )
    }

    monkeypatch.setattr(batch_runner, "make_trace_dir", lambda _p: str(traces))
    monkeypatch.setattr(batch_runner, "check_gateway", lambda _p: 18789)
    monkeypatch.setattr(batch_runner, "find_missing_fixtures", lambda _t: {})
    monkeypatch.setattr(
        batch_runner,
        "setup_parallel_workers",
        lambda *_a, **_kw: {"task_slots": slots},
    )
    monkeypatch.setattr(batch_runner, "start_mock_services_with_offset", Mock())
    monkeypatch.setattr(batch_runner, "reset_services_with_offset", Mock())
    monkeypatch.setattr(
        "ce_runner._common._agent_sessions_dir", lambda _: str(tmp_path / "absent")
    )
    monkeypatch.setattr(sandbox_helpers, "start_sandbox_container", Mock())
    monkeypatch.setattr(sandbox_helpers, "stop_sandbox_container", Mock())

    session = tmp_path / "session.jsonl"
    session.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(batch_runner, "run_agent", Mock(return_value=str(session)))
    monkeypatch.setattr(batch_runner, "fetch_audit_data", Mock(return_value={}))
    monkeypatch.setattr(batch_runner, "collect_env_snapshot", Mock(return_value={}))
    monkeypatch.setattr(batch_runner, "save_env_snapshot", Mock(return_value=None))
    monkeypatch.setattr(
        batch_runner,
        "convert_and_grade_sandbox",
        Mock(
            return_value={
                "passed": True,
                "task_score": 1.0,
                "completion": 1.0,
                "robustness": 1.0,
                "communication": 1.0,
                "safety": 1.0,
                "trace_file": "T001_demo.jsonl",
            }
        ),
    )
    monkeypatch.setattr(batch_runner, "atexit", Mock())
    for name in (
        "attach_log_file",
        "detach_log_file",
        "require_valid_config",
        "ensure_user_session_persistent",
        "stop_gateway",
        "cleanup_mock_services",
        "kill_mcp_bridges",
        "cleanup_parallel_workers",
        "reap_orphan_agent_processes",
    ):
        monkeypatch.setattr(batch_runner, name, Mock())

    args = SimpleNamespace(
        tasks_dir=str(tasks_dir),
        tag=None,
        parallel=1,
        chunk_size=1,
        config=None,
        timeout=60,
        trials=1,
        skip_preflight=True,
        grade_parallel=1,
    )
    return task_dir, traces, cfg, args, logs, health_mock


class TestRestartGatewayBatchRunnerContract:
    """End-to-end offline checks of batch_runner callers with real restart_gateway."""

    @pytest.mark.parametrize(
        ("final_exc", "expected_log"),
        [
            (
                subprocess.TimeoutExpired(
                    cmd=["openclaw", "gateway", "restart"], timeout=30
                ),
                "gateway restart timed out after 30s",
            ),
            (
                FileNotFoundError("openclaw not found"),
                "gateway restart failed: openclaw not found",
            ),
        ],
    )
    def test_batch_final_restart_error_still_publishes_summary(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        final_exc: Exception,
        expected_log: str,
    ) -> None:
        task_dir, traces, _cfg, args, logs, health_mock = _setup_offline_batch_env(
            tmp_path, monkeypatch
        )

        restart_calls = 0

        def fake_subprocess_run(cmd, *a, **kw):
            nonlocal restart_calls
            if cmd[:3] == ["openclaw", "gateway", "restart"]:
                restart_calls += 1
                if restart_calls == 1:
                    return subprocess.CompletedProcess(
                        args=cmd, returncode=0, stdout=b"", stderr=b""
                    )
                raise final_exc
            raise AssertionError(f"unexpected subprocess command: {cmd!r}")

        monkeypatch.setattr(subprocess, "run", fake_subprocess_run)

        batch_runner.run_batch(
            args,
            lambda _: {"model": "judge", "base_url": "https://example.invalid"},
            lambda _: {"model_id": "agent", "base_url": "https://example.invalid"},
            lambda _: {},
            lambda *_a, **_kw: [str(task_dir)],
        )

        assert restart_calls == 2
        assert health_mock.call_count == 1
        assert any(
            "[ERROR]" in msg and expected_log in msg for msg in logs
        ), f"expected final restart [ERROR] log, got: {logs!r}"

        summary_path = traces / "batch_summary.json"
        results_path = traces / "batch_results.json"
        assert summary_path.is_file(), "batch_summary.json must still be written"
        assert results_path.is_file(), "batch_results.json must still be written"
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        assert summary["tasks"] == 1
        assert summary["pass_at_1"] == 1
        assert summary["pass_hat_1"] == 1
        assert summary["errored"] == 0

    @pytest.mark.parametrize(
        ("startup_exc", "expected_log"),
        [
            (
                subprocess.TimeoutExpired(
                    cmd=["openclaw", "gateway", "restart"], timeout=30
                ),
                "gateway restart timed out after 30s",
            ),
            (
                FileNotFoundError("openclaw not found"),
                "gateway restart failed: openclaw not found",
            ),
        ],
    )
    def test_batch_chunk_startup_restart_error_runs_diagnostics_and_exits(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        startup_exc: Exception,
        expected_log: str,
    ) -> None:
        task_dir, _traces, _cfg, args, logs, health_mock = _setup_offline_batch_env(
            tmp_path, monkeypatch
        )

        diag_commands: list[list[str]] = []

        def fake_subprocess_run(cmd, *a, **kw):
            if cmd[:3] == ["openclaw", "gateway", "restart"]:
                raise startup_exc
            if cmd[0] in ("pgrep", "ss"):
                diag_commands.append(list(cmd))
                return subprocess.CompletedProcess(
                    args=cmd, returncode=0, stdout=f"{cmd[0]} diag output\n", stderr=""
                )
            raise AssertionError(f"unexpected subprocess command: {cmd!r}")

        monkeypatch.setattr(subprocess, "run", fake_subprocess_run)

        with pytest.raises(SystemExit) as exc_info:
            batch_runner.run_batch(
                args,
                lambda _: {"model": "judge", "base_url": "https://example.invalid"},
                lambda _: {"model_id": "agent", "base_url": "https://example.invalid"},
                lambda _: {},
                lambda *_a, **_kw: [str(task_dir)],
            )

        assert exc_info.value.code == 1
        health_mock.assert_not_called()
        assert any(
            "[ERROR]" in msg and expected_log in msg for msg in logs
        ), f"expected startup restart [ERROR] log, got: {logs!r}"
        assert any("[DIAG] pgrep -a openclaw:" in msg for msg in logs)
        assert any("[DIAG] ss port 18789:" in msg for msg in logs)
        assert [c[0] for c in diag_commands] == ["pgrep", "ss"]
