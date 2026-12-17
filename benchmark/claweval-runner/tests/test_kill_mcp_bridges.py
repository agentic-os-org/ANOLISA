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

"""Test kill_mcp_bridges — leaked openclaw MCP stdio bridge reaper.

Covers ce_runner.infra.kill_mcp_bridges:
- Filters to processes whose argv contains ce_runner.mcp_mock_services or
  ce_runner.mcp_sandbox_tools
- Optional task_yaml argument restricts to bridges whose argv references that
  exact absolute path
- Returns the number of pids reaped
- Real-process smoke test: spawn a sleeper with the matching argv and confirm
  it is reaped within a couple of seconds
"""

from __future__ import annotations

import signal
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))


def _ps_output(lines: list[str]) -> MagicMock:
    """Build a fake subprocess.run result with a ps-style header + rows."""
    result = MagicMock()
    result.returncode = 0
    result.stdout = "  PID  PPID  PGID COMMAND\n" + "\n".join(lines) + "\n"
    return result


class TestKillMcpBridges:
    def test_matches_mock_services_bridge(self):
        from ce_runner.infra import kill_mcp_bridges

        lines = [
            "100 1 100 python -m ce_runner.mcp_mock_services --task-yaml /abs/x.yaml",
            "200 1 200 python -m ce_runner.mcp_sandbox_tools --task-yaml /abs/x.yaml",
            "300 1 300 openclaw gateway",
            "400 1 400 python unrelated_script.py",
        ]
        with patch("ce_runner.infra.subprocess.run",
                   return_value=_ps_output(lines)), \
             patch("ce_runner.infra.os.killpg", create=True) as mock_killpg, \
             patch("ce_runner.infra.os.getpid", return_value=99999):
            n = kill_mcp_bridges()

        killed = {c.args[0] for c in mock_killpg.call_args_list}
        assert killed == {100, 200}
        assert n == 2

    def test_task_yaml_filter(self):
        from ce_runner.infra import kill_mcp_bridges

        lines = [
            "100 1 100 python -m ce_runner.mcp_mock_services --task-yaml /abs/x.yaml",
            "200 1 200 python -m ce_runner.mcp_sandbox_tools --task-yaml /abs/y.yaml",
        ]
        with patch("ce_runner.infra.subprocess.run",
                   return_value=_ps_output(lines)), \
             patch("ce_runner.infra.os.killpg", create=True) as mock_killpg, \
             patch("ce_runner.infra.os.getpid", return_value=99999):
            n = kill_mcp_bridges("/abs/x.yaml")

        killed = {c.args[0] for c in mock_killpg.call_args_list}
        assert killed == {100}
        assert n == 1

    def test_skips_self_and_init(self):
        from ce_runner.infra import kill_mcp_bridges

        lines = [
            "1 0 1 python -m ce_runner.mcp_mock_services --task-yaml /abs/x.yaml",
            "99999 1 99999 python -m ce_runner.mcp_mock_services --task-yaml /abs/x.yaml",
            "200 1 200 python -m ce_runner.mcp_mock_services --task-yaml /abs/x.yaml",
        ]
        with patch("ce_runner.infra.subprocess.run",
                   return_value=_ps_output(lines)), \
             patch("ce_runner.infra.os.killpg", create=True) as mock_killpg, \
             patch("ce_runner.infra.os.getpid", return_value=99999):
            n = kill_mcp_bridges()

        killed = {c.args[0] for c in mock_killpg.call_args_list}
        assert killed == {200}
        assert n == 1

    def test_ps_failure_returns_zero(self):
        from ce_runner.infra import kill_mcp_bridges

        with patch("ce_runner.infra.subprocess.run",
                   side_effect=OSError("ps not found")), \
             patch("ce_runner.infra.os.killpg", create=True) as mock_killpg:
            n = kill_mcp_bridges()

        mock_killpg.assert_not_called()
        assert n == 0

    def test_same_pgid_signals_pid_instead_of_caller_group(self):
        from ce_runner.infra import kill_mcp_bridges

        lines = [
            "200 1 88888 python -m ce_runner.mcp_mock_services --task-yaml /abs/x.yaml",
            "300 1 1 python -m ce_runner.mcp_sandbox_tools --task-yaml /abs/x.yaml",
        ]
        with patch("ce_runner.infra.subprocess.run",
                   return_value=_ps_output(lines)), \
             patch("ce_runner.infra.os.getpid", return_value=99999), \
             patch("ce_runner.infra.os.getpgrp", return_value=88888, create=True), \
             patch("ce_runner.infra.os.killpg", create=True) as mock_killpg, \
             patch("ce_runner.infra.os.kill") as mock_kill:
            n = kill_mcp_bridges()

        mock_killpg.assert_not_called()
        assert mock_kill.call_args_list == [
            ((200, signal.SIGTERM),),
            ((300, signal.SIGTERM),),
        ]
        assert n == 2

    def test_shared_gateway_pgid_spares_gateway_and_sibling_tasks(self):
        """A bridge inheriting gateway's PGID must never trigger killpg(gateway_pgid)."""
        from ce_runner.infra import kill_mcp_bridges

        lines = [
            "300 1 300 openclaw gateway",
            "501 300 300 python -m ce_runner.mcp_mock_services --task-yaml /abs/task_a.yaml",
            "505 501 300 python helper_worker.py",
            "502 300 300 python -m ce_runner.mcp_mock_services --task-yaml /abs/task_b.yaml",
        ]
        with patch("ce_runner.infra.subprocess.run",
                   return_value=_ps_output(lines)), \
             patch("ce_runner.infra.os.getpid", return_value=99999), \
             patch("ce_runner.infra.os.getpgrp", return_value=77777, create=True), \
             patch("ce_runner.infra.os.killpg", create=True) as mock_killpg, \
             patch("ce_runner.infra.os.kill") as mock_kill:
            n = kill_mcp_bridges("/abs/task_a.yaml")

        mock_killpg.assert_not_called()
        killed_pids = [c.args[0] for c in mock_kill.call_args_list]
        assert set(killed_pids) == {501, 505}
        assert all(c.args[1] == signal.SIGTERM for c in mock_kill.call_args_list)
        assert n == 2

    def test_isolated_pgid_with_descendant_uses_single_killpg(self):
        """When a bridge and its descendant are the sole members of a PGID, killpg once."""
        from ce_runner.infra import kill_mcp_bridges

        lines = [
            "300 1 300 openclaw gateway",
            "501 300 501 python -m ce_runner.mcp_mock_services --task-yaml /abs/task_a.yaml",
            "505 501 501 python helper_worker.py",
            "502 300 502 python -m ce_runner.mcp_mock_services --task-yaml /abs/task_b.yaml",
        ]
        with patch("ce_runner.infra.subprocess.run",
                   return_value=_ps_output(lines)), \
             patch("ce_runner.infra.os.getpid", return_value=99999), \
             patch("ce_runner.infra.os.getpgrp", return_value=77777, create=True), \
             patch("ce_runner.infra.os.killpg", create=True) as mock_killpg, \
             patch("ce_runner.infra.os.kill") as mock_kill:
            n = kill_mcp_bridges("/abs/task_a.yaml")

        mock_killpg.assert_called_once_with(501, signal.SIGTERM)
        mock_kill.assert_not_called()
        assert n == 2

    def test_task_yaml_exact_token_avoids_prefix_collision(self):
        """--task-yaml /abs/x.yaml must not match /abs/x.yaml.bak or --other /abs/x.yaml."""
        from ce_runner.infra import kill_mcp_bridges

        lines = [
            "100 1 100 python -m ce_runner.mcp_mock_services --task-yaml /abs/x.yaml",
            "101 1 101 python -m ce_runner.mcp_mock_services --task-yaml /abs/x.yaml.bak",
            "102 1 102 python -m ce_runner.mcp_mock_services --task-yaml=/abs/x.yaml",
            "103 1 103 python -m ce_runner.mcp_mock_services --task-yaml /abs/x.yaml/extra",
            "104 1 104 python -m ce_runner.mcp_sandbox_tools --other /abs/x.yaml --task-yaml /abs/y.yaml",
            "105 1 105 python -m ce_runner.mcp_mock_services --task-yaml /abs/dir/../x.yaml",
        ]
        with patch("ce_runner.infra.subprocess.run",
                   return_value=_ps_output(lines)), \
             patch("ce_runner.infra.os.getpid", return_value=99999), \
             patch("ce_runner.infra.os.getpgrp", return_value=77777, create=True), \
             patch("ce_runner.infra.os.killpg", create=True) as mock_killpg:
            n = kill_mcp_bridges("/abs/x.yaml")

        killed = {c.args[0] for c in mock_killpg.call_args_list}
        assert killed == {100, 102, 105}
        assert n == 3

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX ps/process groups required")
    def test_real_process_reaped(self):
        """Smoke test: spawn a sleeper carrying the bridge marker in its argv
        and confirm kill_mcp_bridges('/tmp/fake.yaml') terminates it.
        """
        from ce_runner.infra import kill_mcp_bridges

        # argv: real python interpreter, a tiny -c that just sleeps, then
        # extra positional tokens that ps will surface so our scanner can
        # match on argv substrings.
        proc = subprocess.Popen(
            [
                sys.executable,
                "-c", "import time; time.sleep(60)",
                "ce_runner.mcp_mock_services",
                "--task-yaml", "/tmp/fake.yaml",
            ],
            start_new_session=True,
        )
        try:
            # Give the OS a moment to register the new process.
            time.sleep(0.2)

            n = kill_mcp_bridges("/tmp/fake.yaml")
            assert n == 1, f"expected 1 reaped, got {n}"

            # Wait for the process to exit (SIGTERM should be quick).
            for _ in range(20):
                if proc.poll() is not None:
                    break
                time.sleep(0.1)
            assert proc.poll() is not None, "sleeper did not exit after SIGTERM"
        finally:
            if proc.poll() is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                proc.wait(timeout=5)
