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

"""Test infrastructure functions: Gateway, mock services, and session management.

Covers:
- Gateway service health check and management
- Mock service start/stop/reset
- Session cleanup logic
- Container lifecycle management (for M tasks)
- Port allocation and availability checks

Task type coverage:
- T tasks: Gateway + mock services
- M tasks: Docker container management
- C tasks: Gateway + user_agent session management
"""

import sys
from pathlib import Path
from unittest.mock import patch, MagicMock, call
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))


class TestGatewayService:
    """Test Gateway service management."""

    def test_gateway_check_function_exists(self):
        """Gateway check function is available."""
        from ce_runner.infra import check_gateway
        
        # Function should be callable
        assert callable(check_gateway)

    def test_restart_gateway_fails_fast_on_nonzero_restart(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        """Non-zero gateway restart exit must fail immediately instead of probing stale health."""
        import subprocess
        from ce_runner import infra

        cfg = tmp_path / "openclaw.json"
        cfg.write_text('{"gateway": {"mode": "local"}}', encoding="utf-8")

        monkeypatch.setattr(infra, "_gateway_env", lambda *_a, **_kw: {})
        monkeypatch.setattr(infra, "_check_user_bus", lambda _env: None)
        monkeypatch.setattr(infra.time, "sleep", lambda _s: None)
        monkeypatch.setattr(
            infra.subprocess,
            "run",
            lambda *a, **kw: subprocess.CompletedProcess(
                args=["openclaw", "gateway", "restart"],
                returncode=1,
                stdout=b"",
                stderr=b"systemctl restart failed",
            ),
        )
        health_mock = MagicMock(return_value=MagicMock(status_code=200))
        monkeypatch.setattr(infra.httpx, "get", health_mock)

        assert infra.restart_gateway(str(cfg), 18789) is False
        health_mock.assert_not_called()


    @pytest.mark.parametrize(
        ("stdout", "stderr", "stdout_text", "stderr_text"),
        [
            (b"starting gateway", b"systemctl timed out", "starting gateway", "systemctl timed out"),
            ("starting gateway", "systemctl timed out", "starting gateway", "systemctl timed out"),
            (None, None, "", ""),
        ],
    )
    def test_restart_gateway_timeout_logs_output_and_returns_false(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        stdout,
        stderr,
        stdout_text: str,
        stderr_text: str,
    ):
        import subprocess
        from ce_runner import infra

        cfg = tmp_path / "openclaw.json"
        cfg.write_text('{"gateway": {"mode": "local"}}', encoding="utf-8")
        monkeypatch.setattr(infra, "_gateway_env", lambda *_a, **_kw: {})
        monkeypatch.setattr(infra, "_check_user_bus", lambda _env: None)
        sleep_mock = MagicMock()
        monkeypatch.setattr(infra.time, "sleep", sleep_mock)
        health_mock = MagicMock(return_value=MagicMock(status_code=200))
        monkeypatch.setattr(infra.httpx, "get", health_mock)

        def timeout_run(*args, **kwargs):
            raise subprocess.TimeoutExpired(
                ["openclaw", "gateway", "restart"], 30, stdout, stderr
            )

        monkeypatch.setattr(infra.subprocess, "run", timeout_run)
        assert infra.restart_gateway(str(cfg), 18789) is False
        output = capsys.readouterr().out
        assert "[ERROR] gateway restart timed out after 30s" in output
        if stderr_text:
            assert f"[ERROR] gateway restart stderr: {stderr_text}" in output
        if stdout_text:
            assert f"[ERROR] gateway restart stdout: {stdout_text}" in output
        sleep_mock.assert_not_called()
        health_mock.assert_not_called()

    @pytest.mark.parametrize(
        ("error", "message"),
        [
            (
                __import__("subprocess").SubprocessError("spawn failed"),
                "gateway restart failed: spawn failed",
            ),
            (
                FileNotFoundError(2, "No such file or directory", "openclaw"),
                "gateway restart failed:",
            ),
        ],
    )
    def test_restart_gateway_subprocess_error_returns_false_without_polling(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        error: Exception,
        message: str,
    ):
        from ce_runner import infra

        cfg = tmp_path / "openclaw.json"
        cfg.write_text('{"gateway": {"mode": "local"}}', encoding="utf-8")
        monkeypatch.setattr(infra, "_gateway_env", lambda *_a, **_kw: {})
        monkeypatch.setattr(infra, "_check_user_bus", lambda _env: None)
        sleep_mock = MagicMock()
        monkeypatch.setattr(infra.time, "sleep", sleep_mock)
        health_mock = MagicMock(return_value=MagicMock(status_code=200))
        monkeypatch.setattr(infra.httpx, "get", health_mock)
        monkeypatch.setattr(infra.subprocess, "run", MagicMock(side_effect=error))

        assert infra.restart_gateway(str(cfg), 18789) is False
        assert message in capsys.readouterr().out
        sleep_mock.assert_not_called()
        health_mock.assert_not_called()


class TestMockServices:
    """Test mock service management."""

    def test_mock_service_reset_function_exists(self):
        """Mock service reset function is available."""
        from ce_runner.infra import reset_services
        
        # Function should be callable
        assert callable(reset_services)

    def test_mock_service_reset_no_yaml(self):
        """Reset mock services without task yaml."""
        from ce_runner.infra import reset_services
        
        # Should handle None gracefully
        with patch('ce_runner.infra.httpx.post', side_effect=Exception("Connection refused")):
            reset_services(None)


class TestSessionCleanup:
    """Test session cleanup logic."""

    @pytest.fixture
    def agent_tmp(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        from ce_runner import infra

        def local_path(name: str) -> Path:
            return tmp_path if name == "/tmp" else Path(name)

        monkeypatch.setattr(infra, "Path", local_path)
        return tmp_path

    def test_cleanup_keeps_results_for_another_pid(self, agent_tmp: Path) -> None:
        from ce_runner.infra import cleanup_session

        session_id = "claweval-T001-1700000000-123"

        def artifacts(sid: str) -> list[Path]:
            return [
                agent_tmp / f"openclaw_agent_result_{sid}.json",
                agent_tmp / f"openclaw_agent_{sid}.err",
                agent_tmp / f"openclaw_agent_result_{sid}_cont.json",
                agent_tmp / f"openclaw_agent_{sid}_cont.err",
            ]

        own = artifacts(session_id)
        other = artifacts(session_id + "4")
        for path in own + other:
            path.write_text(path.name, encoding="utf-8")

        cleanup_session("", session_id)

        assert all(not path.exists() for path in own)
        for path in other:
            assert path.read_text(encoding="utf-8") == path.name

    def test_cleanup_continues_after_one_file_fails(
        self, agent_tmp: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from ce_runner.infra import cleanup_session

        blocked = agent_tmp / "openclaw_agent_result_trial.json"
        blocked.mkdir()
        remaining = agent_tmp / "openclaw_agent_result_trial_cont.json"
        remaining.touch()

        cleanup_session("", "trial")
        cleanup_session("", "trial")

        assert blocked.is_dir()
        assert not remaining.exists()
        assert blocked.name in capsys.readouterr().out

    def test_cleanup_session_file(self, tmp_path):
        """Cleanup removes session file."""
        from ce_runner.infra import cleanup_session
        
        session_file = tmp_path / "session.jsonl"
        session_file.write_text('{"type": "message"}\n')
        
        # Should not raise
        cleanup_session(str(session_file))
        
        # File should be removed
        assert not session_file.exists()

    def test_cleanup_missing_session(self, tmp_path):
        """Cleanup handles missing session file gracefully."""
        from ce_runner.infra import cleanup_session
        
        session_file = tmp_path / "nonexistent.jsonl"
        
        # Should not raise
        cleanup_session(str(session_file))

    def test_cleanup_escapes_glob_metacharacters_in_session_stem(self, tmp_path: Path) -> None:
        """Session stems with glob metacharacters only delete their own sidecars."""
        import os
        from ce_runner.infra import cleanup_session

        cases = [("task[1]", "checkpoint")]
        if os.name == "posix":
            cases.append(("task*", "deleted"))
        for stem, sidecar_ext in cases:
            case_dir = tmp_path / sidecar_ext
            case_dir.mkdir()
            session_file = case_dir / f"{stem}.jsonl"
            own_sidecar = case_dir / f"{stem}.{sidecar_ext}"
            other_file = case_dir / "task1.jsonl"
            for path in (session_file, own_sidecar, other_file):
                path.write_text(path.name, encoding="utf-8")

            cleanup_session(str(session_file))

            assert not session_file.exists()
            assert not own_sidecar.exists(), f"{own_sidecar.name} should be removed"
            assert other_file.exists(), f"unrelated {other_file.name} must be preserved"


class TestPortManagement:
    """Test port allocation and availability."""

    def test_check_port_available(self):
        """Check if port is available."""
        # Port management is handled internally by infra module
        # This is a placeholder test
        assert True


class TestContainerManagement:
    """Test Docker container management (M tasks)."""

    def test_container_lifecycle_mock(self):
        """Mock container start/stop lifecycle."""
        # This is a placeholder - actual implementation may vary
        # Container management is typically handled in sandbox.py
        pass


class TestEnvironmentSnapshot:
    """Test environment snapshot management."""

    def test_snapshot_file_creation(self, tmp_path):
        """Create environment snapshot file."""
        # Environment snapshot is created during M task execution
        # This tests the file handling logic
        snapshot_file = tmp_path / "env_snapshot.json"
        snapshot_file.write_text('{"files": [], "commands": []}')
        
        assert snapshot_file.exists()
        content = snapshot_file.read_text()
        assert "files" in content
