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

"""Test agent CLI process-group isolation and reclamation (memory-leak fix).

Covers Layer 1 of the orphan-process fix in ce_runner.agent:
- The openclaw CLI is launched with ``start_new_session=True`` so it becomes
  a process-group leader (lets us kill detached grandchildren as a group).
- The process group is always SIGKILL-reaped in ``finally`` so background
  grandchildren never survive a normal CLI exit.
- On timeout the group is SIGTERM'd, then escalated to SIGKILL if the CLI
  does not exit within the grace window.

All OS-level process calls are mocked so the test never spawns real work.
"""

import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))


def _write_text_task(tmp_path: Path) -> str:
    """A minimal text-only task (no attachments => CLI path)."""
    task_yaml = tmp_path / "task.yaml"
    task_yaml.write_text(
        "task_id: T001_demo\n"
        "prompt:\n"
        "  text: hello world\n"
    )
    return str(task_yaml)


def _fake_popen(pid: int = 4242, *, returncode_on_reap: int = 0) -> MagicMock:
    """Build a fake unreaped pipe-free Popen that sets returncode only on wait()."""
    proc = MagicMock(spec=subprocess.Popen)
    proc.pid = pid
    proc.stdin = None
    proc.stdout = None
    proc.stderr = None
    proc.returncode = None

    def _reap(timeout=None):
        proc.returncode = returncode_on_reap
        return returncode_on_reap

    proc.wait.side_effect = _reap
    proc.poll.side_effect = lambda: proc.returncode
    return proc


class _FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class TestAgentProcessGroupIsolation:
    """Layer 1: the CLI runs in its own session and is group-reaped while owned."""

    def test_cli_launched_in_new_session(self, tmp_path):
        """run_agent must spawn the CLI with start_new_session=True."""
        from ce_runner.agent import run_agent

        task_yaml = _write_text_task(tmp_path)
        proc = _fake_popen()

        with patch("ce_runner.agent.subprocess.Popen", return_value=proc) as mock_popen, \
             patch("ce_runner.agent.os.waitid", return_value=SimpleNamespace(si_pid=4242), create=True), \
             patch("ce_runner.agent.os.killpg", create=True), \
             patch("ce_runner.agent.os.getpgid", side_effect=lambda p: p, create=True), \
             patch("ce_runner.agent._extract_session_id_from_result", return_value=""), \
             patch("ce_runner.agent._find_session_file", return_value="/tmp/s.jsonl"):
            run_agent("claweval-T001-t1", task_yaml, timeout=10)

        assert mock_popen.call_args.kwargs.get("start_new_session") is True

    def test_process_group_reaped_on_normal_exit(self, tmp_path):
        """On a clean CLI exit, SIGKILL is sent while unreaped and reap follows."""
        from ce_runner.agent import run_agent

        task_yaml = _write_text_task(tmp_path)
        proc = _fake_popen(pid=4242)
        events: list[tuple] = []

        def record_killpg(pgid, sig):
            assert proc.returncode is None, "signal sent after proc was reaped"
            events.append(("killpg", pgid, sig))

        def record_wait(timeout=None):
            events.append(("wait",))
            proc.returncode = 0
            return 0

        proc.wait.side_effect = record_wait

        with patch("ce_runner.agent.subprocess.Popen", return_value=proc), \
             patch("ce_runner.agent.os.waitid", return_value=SimpleNamespace(si_pid=4242), create=True), \
             patch("ce_runner.agent.os.killpg", side_effect=record_killpg, create=True), \
             patch("ce_runner.agent.os.getpgid", side_effect=lambda p: p, create=True), \
             patch("ce_runner.agent._extract_session_id_from_result", return_value=""), \
             patch("ce_runner.agent._find_session_file", return_value="/tmp/s.jsonl"):
            run_agent("claweval-T001-t1", task_yaml, timeout=10)

        assert events == [("killpg", 4242, signal.SIGKILL), ("wait",)]

    def test_timeout_escalates_sigterm_then_sigkill(self, tmp_path):
        """On timeout: SIGTERM while owned, then SIGKILL after grace wait, then reap."""
        from ce_runner.agent import run_agent

        task_yaml = _write_text_task(tmp_path)
        proc = _fake_popen(pid=777, returncode_on_reap=-9)
        clock = _FakeClock()
        events: list[tuple] = []

        def record_killpg(pgid, sig):
            assert proc.returncode is None, "signal sent after proc was reaped"
            events.append(("killpg", pgid, sig))

        def record_wait(timeout=None):
            events.append(("wait",))
            proc.returncode = -9
            return -9

        proc.wait.side_effect = record_wait

        with patch("ce_runner.agent.subprocess.Popen", return_value=proc), \
             patch("ce_runner.agent.os.waitid", return_value=None, create=True), \
             patch("ce_runner.agent.time.monotonic", clock.monotonic), \
             patch("ce_runner.agent.time.sleep", clock.sleep), \
             patch("ce_runner.agent.os.killpg", side_effect=record_killpg, create=True), \
             patch("ce_runner.agent.os.getpgid", side_effect=lambda p: p, create=True), \
             patch("ce_runner.agent._extract_session_id_from_result", return_value=""), \
             patch("ce_runner.agent._find_session_file", return_value="/tmp/s.jsonl"):
            run_agent("claweval-T001-t1", task_yaml, timeout=1)

        assert events == [
            ("killpg", 777, signal.SIGTERM),
            ("killpg", 777, signal.SIGKILL),
            ("wait",),
        ]

    def test_reap_swallows_missing_group(self, tmp_path):
        """A ProcessLookupError during group reap must not propagate."""
        from ce_runner.agent import run_agent

        task_yaml = _write_text_task(tmp_path)
        proc = _fake_popen()

        with patch("ce_runner.agent.subprocess.Popen", return_value=proc), \
             patch("ce_runner.agent.os.waitid", return_value=SimpleNamespace(si_pid=4242), create=True), \
             patch("ce_runner.agent.os.getpgid", side_effect=ProcessLookupError(), create=True), \
             patch("ce_runner.agent.os.killpg", side_effect=ProcessLookupError(), create=True), \
             patch("ce_runner.agent._extract_session_id_from_result", return_value=""), \
             patch("ce_runner.agent._find_session_file", return_value="/tmp/s.jsonl"):
            # Should not raise even though getpgid/killpg report missing group.
            result = run_agent("claweval-T001-t1", task_yaml, timeout=10)

        assert result == "/tmp/s.jsonl"
        proc.wait.assert_called_once()

    def test_continue_session_runs_in_new_session(self, tmp_path):
        """_run_agent_continue applies the same ownership-retaining process-group cleanup."""
        from ce_runner.agent import _run_agent_continue

        proc = _fake_popen(pid=4242)
        events: list[tuple] = []

        def record_killpg(pgid, sig):
            assert proc.returncode is None, "signal sent after proc was reaped"
            events.append(("killpg", pgid, sig))

        def record_wait(timeout=None):
            events.append(("wait",))
            proc.returncode = 0
            return 0

        proc.wait.side_effect = record_wait

        with patch("ce_runner.agent.subprocess.Popen", return_value=proc) as mock_popen, \
             patch("ce_runner.agent.os.waitid", return_value=SimpleNamespace(si_pid=4242), create=True), \
             patch("ce_runner.agent.os.killpg", side_effect=record_killpg, create=True), \
             patch("ce_runner.agent.os.getpgid", side_effect=lambda p: p, create=True), \
             patch("ce_runner.agent._extract_session_id_from_result", return_value=""), \
             patch("ce_runner.agent._find_session_file", return_value="/tmp/s.jsonl"):
            _run_agent_continue("claweval-T001-t1", "follow up", timeout=10)

        assert mock_popen.call_args.kwargs.get("start_new_session") is True
        assert events == [("killpg", 4242, signal.SIGKILL), ("wait",)]
