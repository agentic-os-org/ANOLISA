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

"""Process-group safety, descendant sweeping, and mock-service cleanup tests.

Covers:
- cleanup_mock_services() safe argv filtering, error handling, and descendant cleanup
- Cross-platform guards when POSIX os.getpgrp/getpgid/killpg are absent
- Ancestor protection and multi-level descendant trees under shared/isolated PGIDs
- Quoted and space-containing --task-yaml paths in kill_mcp_bridges()
- Real POSIX setsid gateway + dual bridges + grandchild end-to-end integration
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))


def _ps_output(lines: list[str], *, returncode: int = 0) -> MagicMock:
    result = MagicMock()
    result.returncode = returncode
    result.stdout = "  PID  PPID  PGID COMMAND\n" + "\n".join(lines) + "\n"
    return result


class TestCleanupMockServices:
    def test_targets_real_mock_services_and_spares_unrelated_processes(self):
        from ce_runner.infra import cleanup_mock_services

        lines = [
            "100 1 100 python mock_services/gmail.py --port 8001",
            "101 100 100 python worker_child.py",
            "200 1 200 uvicorn claw_eval.mock_services.slack:app --port 8002",
            "250 1 250 python /opt/ce_runner/_service_exec.py python mock_services/calendar.py",
            "300 1 300 python -m ce_runner.mcp_mock_services --task-yaml /abs/a.yaml",
            "400 1 400 pytest tests/test_mock_services.py",
            "401 1 401 python -m pytest tests/mock_services/test_gmail.py",
            "402 1 402 vim mock_services/gmail.py",
            "403 1 403 grep mock_services /var/log/app.log",
            "404 1 404 openclaw gateway",
        ]
        with patch("ce_runner.infra.subprocess.run",
                   return_value=_ps_output(lines)), \
             patch("ce_runner.infra.os.getpid", return_value=99999), \
             patch("ce_runner.infra.os.getpgrp", return_value=77777, create=True), \
             patch("ce_runner.infra.os.killpg", create=True) as mock_killpg, \
             patch("ce_runner.infra.os.kill") as mock_kill:
            n = cleanup_mock_services()

        killed_pgids = {c.args[0] for c in mock_killpg.call_args_list}
        assert killed_pgids == {100, 200, 250}
        assert all(c.args[1] == signal.SIGTERM for c in mock_killpg.call_args_list)
        mock_kill.assert_not_called()
        assert n == 4

    def test_shared_pgid_signals_service_and_descendants_without_killpg(self):
        from ce_runner.infra import cleanup_mock_services

        lines = [
            "50 1 50 python -m ce_runner.batch_runner",
            "100 50 50 python mock_services/gmail.py --port 8001",
            "101 100 50 python child_worker.py",
            "102 101 50 python grandchild_worker.py",
            "200 50 50 openclaw gateway",
        ]
        with patch("ce_runner.infra.subprocess.run",
                   return_value=_ps_output(lines)), \
             patch("ce_runner.infra.os.getpid", return_value=50), \
             patch("ce_runner.infra.os.getpgrp", return_value=50, create=True), \
             patch("ce_runner.infra.os.killpg", create=True) as mock_killpg, \
             patch("ce_runner.infra.os.kill") as mock_kill:
            n = cleanup_mock_services()

        mock_killpg.assert_not_called()
        killed = {c.args[0] for c in mock_kill.call_args_list}
        assert killed == {100, 101, 102}
        assert n == 3

    def test_ps_failure_and_timeout_do_not_raise(self):
        from ce_runner.infra import cleanup_mock_services

        with patch("ce_runner.infra.subprocess.run",
                   side_effect=subprocess.TimeoutExpired(cmd=["ps"], timeout=10)), \
             patch("ce_runner.infra.os.kill") as mock_kill:
            assert cleanup_mock_services() == 0
        mock_kill.assert_not_called()

        with patch("ce_runner.infra.subprocess.run",
                   return_value=_ps_output(["100 1 100 python mock_services/a.py"], returncode=1)), \
             patch("ce_runner.infra.os.kill") as mock_kill:
            assert cleanup_mock_services() == 0
        mock_kill.assert_not_called()

    def test_parse_ps_output_rejects_invented_non_positive_and_non_ascii_pids(self):
        from ce_runner.infra import _parse_ps_output

        stdout = (
            "  PID  PPID  PGID COMMAND\n"
            "   -1     1   100 python mock_services/neg.py\n"
            "    0     1   100 python mock_services/zero.py\n"
            " 1_23     1   123 python mock_services/underscore.py\n"
            " \u0661\u0662\u0663     1   123 python mock_services/arabic.py\n"
            "  700     1   700 python -c 'x\u2028-1 1 700 python mock_services/injected.py'\n"
            "  701     1   701 python -c 'y\u20290 1 701 python mock_services/injected2.py'\n"
            "  800     1   800 python mock_services/real.py\n"
        )
        entries = _parse_ps_output(stdout)
        assert [e.pid for e in entries] == [700, 701, 800]
        assert entries[0].args.endswith("injected.py'")
        assert entries[1].args.endswith("injected2.py'")

        # Same strictness for 3-column (no PGID) ps output.
        legacy_stdout = (
            "  PID  PPID COMMAND\n"
            "   -1     1 python mock_services/neg.py\n"
            "    0     1 python mock_services/zero.py\n"
            " 1_23     1 python mock_services/underscore.py\n"
            "  900     1 python mock_services/real.py\n"
        )
        assert [e.pid for e in _parse_ps_output(legacy_stdout)] == [900]

    @pytest.mark.parametrize(
        ("args", "expected"),
        [
            ("python3 -c 'import time; time.sleep(120)' mock_services/data.json", False),
            ("python report.py mock_services/data.json", False),
            ("bash -c 'grep x /opt/mock_services/a.py'", False),
            ("env PYTHONPATH=/opt/mock_services/gmail python other_worker.py", False),
            ("python scripts/check_openclaw_env.py --config /tmp/mock_services/openclaw.json", False),
            ("python mock_services/gmail/server.py --port 9101", True),
            ("env FOO=1 python3 mock_services/gmail/server.py --port 9102", True),
            ("python -m mock_services.gmail.server --port 9103", True),
            ("uvicorn mock_services.slack.server:app --port 9105", True),
            ("python src/ce_runner/_service_exec.py python mock_services/gmail/server.py --port 9106", True),
        ],
    )
    def test_is_mock_service_args_matches_only_invocation_target(self, args: str, expected: bool):
        from ce_runner.infra import _is_mock_service_args

        assert _is_mock_service_args(args) is expected

    def test_cleanup_spares_non_target_mentions_and_uses_utf8_replace_for_ps(self):
        from ce_runner.infra import cleanup_mock_services

        lines = [
            "700 1 700 python -c 'x\u2028-1 1 700 python mock_services/evil.py'",
            "701 1 701 python -c 'y\u20280 1 701 python mock_services/evil2.py'",
            "702 1 702 python report.py mock_services/data.json",
            "703 1 703 env PYTHONPATH=/opt/mock_services/gmail python other_worker.py",
            "800 1 800 python mock_services/real.py",
        ]
        with patch("ce_runner.infra.subprocess.run",
                   return_value=_ps_output(lines)) as mock_run, \
             patch("ce_runner.infra.os.getpid", return_value=99999), \
             patch("ce_runner.infra.os.getpgrp", return_value=77777, create=True), \
             patch("ce_runner.infra.os.killpg", create=True) as mock_killpg, \
             patch("ce_runner.infra.os.kill") as mock_kill:
            n = cleanup_mock_services()

        assert mock_run.call_args.kwargs["encoding"] == "utf-8"
        assert mock_run.call_args.kwargs["errors"] == "replace"
        mock_kill.assert_not_called()
        assert [c.args for c in mock_killpg.call_args_list] == [(800, signal.SIGTERM)]
        assert n == 1


class TestPosixGuardsAndTreeIsolation:
    def test_missing_posix_os_attributes_fall_back_to_os_kill(self):
        """When os lacks getpgrp/getpgid/killpg (e.g. Windows), fall back cleanly to os.kill."""
        from ce_runner import infra

        lines = [
            "100 1 100 python -m ce_runner.mcp_mock_services --task-yaml /abs/x.yaml",
            "101 100 100 python helper.py",
            "200 1 200 openclaw agent --session-id claweval-T001-t1",
        ]
        fake_os = MagicMock()
        fake_os.getpid.return_value = 99999
        fake_os.path = os.path
        fake_os.name = os.name
        del fake_os.getpgrp
        del fake_os.getpgid
        del fake_os.killpg

        with patch("ce_runner.infra.subprocess.run",
                   return_value=_ps_output(lines)), \
             patch("ce_runner.infra.os", fake_os):
            n = infra.kill_mcp_bridges("/abs/x.yaml")
            infra.reap_orphan_agent_processes()

        assert n == 2
        killed = [c.args for c in fake_os.kill.call_args_list]
        assert (100, signal.SIGTERM) in killed
        assert (101, signal.SIGTERM) in killed
        assert (200, signal.SIGTERM) in killed

    def test_protects_caller_ancestors_even_if_argv_matches(self):
        """Caller's ancestor chain is never signaled even if its argv matches a pattern."""
        from ce_runner.infra import kill_mcp_bridges

        lines = [
            "50 1 50 python -m ce_runner.mcp_mock_services --task-yaml /abs/x.yaml",
            "60 50 50 python wrapper.py",
            "99999 60 50 python -m pytest",
            "200 1 200 python -m ce_runner.mcp_mock_services --task-yaml /abs/x.yaml",
        ]
        with patch("ce_runner.infra.subprocess.run",
                   return_value=_ps_output(lines)), \
             patch("ce_runner.infra.os.getpid", return_value=99999), \
             patch("ce_runner.infra.os.getpgrp", return_value=50, create=True), \
             patch("ce_runner.infra.os.killpg", create=True) as mock_killpg, \
             patch("ce_runner.infra.os.kill") as mock_kill:
            n = kill_mcp_bridges("/abs/x.yaml")

        mock_killpg.assert_called_once_with(200, signal.SIGTERM)
        mock_kill.assert_not_called()
        assert n == 1

    def test_descendant_in_separate_pgid_is_also_terminated(self):
        """A matched bridge's child that started its own PGID is still swept."""
        from ce_runner.infra import kill_mcp_bridges

        lines = [
            "300 1 300 openclaw gateway",
            "501 300 300 python -m ce_runner.mcp_mock_services --task-yaml /abs/a.yaml",
            "505 501 505 python detached_child.py",
        ]
        with patch("ce_runner.infra.subprocess.run",
                   return_value=_ps_output(lines)), \
             patch("ce_runner.infra.os.getpid", return_value=99999), \
             patch("ce_runner.infra.os.getpgrp", return_value=77777, create=True), \
             patch("ce_runner.infra.os.killpg", create=True) as mock_killpg, \
             patch("ce_runner.infra.os.kill") as mock_kill:
            n = kill_mcp_bridges("/abs/a.yaml")

        mock_kill.assert_called_once_with(501, signal.SIGTERM)
        mock_killpg.assert_called_once_with(505, signal.SIGTERM)
        assert n == 2

    def test_task_yaml_with_spaces_in_path(self):
        """Paths with spaces (quoted or raw ps output) match exact --task-yaml targets."""
        from ce_runner.infra import kill_mcp_bridges

        lines = [
            "100 1 100 python -m ce_runner.mcp_mock_services --task-yaml /abs/my task/x.yaml --mcp-only",
            "101 1 101 python -m ce_runner.mcp_mock_services --task-yaml /abs/my task/x.yaml.bak --mcp-only",
            '102 1 102 python -m ce_runner.mcp_mock_services --task-yaml "/abs/my task/x.yaml" --mcp-only',
        ]
        with patch("ce_runner.infra.subprocess.run",
                   return_value=_ps_output(lines)), \
             patch("ce_runner.infra.os.getpid", return_value=99999), \
             patch("ce_runner.infra.os.getpgrp", return_value=77777, create=True), \
             patch("ce_runner.infra.os.killpg", create=True) as mock_killpg:
            n = kill_mcp_bridges("/abs/my task/x.yaml")

        killed = {c.args[0] for c in mock_killpg.call_args_list}
        assert killed == {100, 102}
        assert n == 2


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX setsid/PGID process tree test")
class TestRealSharedGatewayProcessGroup:
    def test_shared_pgid_bridge_cleanup_preserves_gateway_and_sibling(self, tmp_path):
        """Real POSIX process tree: setsid gateway spawns task A (+grandchild) & task B
        in the same PGID; killing task A reaps task A and its grandchild while gateway
        and task B stay alive.
        """
        from ce_runner.infra import kill_mcp_bridges

        task_a = str(tmp_path / "task_a.yaml")
        task_b = str(tmp_path / "task_b.yaml")
        pids_file = tmp_path / "pids.txt"

        gateway_script = (
            "import subprocess, sys, time\n"
            "task_a, task_b, pids_file = sys.argv[1], sys.argv[2], sys.argv[3]\n"
            "child_a_code = (\n"
            "    'import subprocess, sys, time; '\n"
            "    'g = subprocess.Popen([sys.executable, \"-c\", \"import time; time.sleep(60)\"]); '\n"
            "    'print(g.pid, flush=True); time.sleep(60)'\n"
            ")\n"
            "pa = subprocess.Popen(\n"
            "    [sys.executable, '-c', child_a_code, 'ce_runner.mcp_mock_services', '--task-yaml', task_a],\n"
            "    stdout=subprocess.PIPE, text=True,\n"
            ")\n"
            "grandchild_pid = int(pa.stdout.readline().strip())\n"
            "pb = subprocess.Popen(\n"
            "    [sys.executable, '-c', 'import time; time.sleep(60)', 'ce_runner.mcp_mock_services', '--task-yaml', task_b],\n"
            ")\n"
            "with open(pids_file, 'w', encoding='utf-8') as f:\n"
            "    f.write(f'{pa.pid} {grandchild_pid} {pb.pid}\\n')\n"
            # Reap A so kill(pid, 0) cannot find a zombie. The gateway
            # must stay alive with B until the test tears down the group.
            "pa.wait()\n"
            "pb.wait()\n"
        )

        gateway = subprocess.Popen(
            [sys.executable, "-c", gateway_script, task_a, task_b, str(pids_file)],
            start_new_session=True,
        )
        child_pids: list[int] = []
        try:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not pids_file.exists():
                time.sleep(0.05)
            assert pids_file.exists(), "simulated gateway failed to spawn bridges"
            pid_a, pid_grandchild, pid_b = [
                int(x) for x in pids_file.read_text(encoding="utf-8").split()
            ]
            child_pids = [pid_a, pid_grandchild, pid_b]

            n = kill_mcp_bridges(task_a)
            assert n >= 2

            # Wait for task_a and its grandchild to exit
            for dead_pid in (pid_a, pid_grandchild):
                wait_until = time.monotonic() + 3.0
                while time.monotonic() < wait_until:
                    try:
                        os.kill(dead_pid, 0)
                    except ProcessLookupError:
                        break
                    time.sleep(0.05)
                with pytest.raises(ProcessLookupError):
                    os.kill(dead_pid, 0)

            # Gateway and sibling task_b must remain alive
            assert gateway.poll() is None
            os.kill(pid_b, 0)
        finally:
            try:
                os.killpg(gateway.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            for p in child_pids:
                try:
                    os.kill(p, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            gateway.wait(timeout=5)
