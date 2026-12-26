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

"""Regression tests for CLI process-group capture, grandchild reaping, and safety.

Covers three defects in ``ce_runner.agent``:
1. Capturing the PGID before ``proc.communicate()`` reaps ``proc.pid`` so
   ``finally`` can still ``SIGKILL`` surviving background grandchildren after
   normal exit or timeout.
2. Never calling ``os.getpgid(proc.pid)`` after reap, preventing PID-reuse
   hazards that could signal an unrelated process group.
3. Reaping ``proc`` via ``proc.wait()`` on ``KeyboardInterrupt`` (or any other
   ``BaseException``) so no zombie CLI process is left behind.
4. Backward compatibility of ``_terminate_process_group(proc)`` including
   non-POSIX fallback when ``os.killpg`` is unavailable.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from ce_runner import agent


def _setup_agent_io(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """Isolate session directory and /tmp CLI logs inside *tmp_path*."""
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    monkeypatch.setattr(agent, "SESSIONS_DIR", str(sessions))
    monkeypatch.setattr(agent, "_agent_sessions_dir", lambda _: str(sessions))
    monkeypatch.setattr(agent, "_tls", SimpleNamespace())

    real_open = open

    def local_open(path, *args, **kwargs):
        p = Path(path)
        if p.parent == Path("/tmp") and p.name.startswith("openclaw_agent"):
            p = tmp_path / p.name
        return real_open(p, *args, **kwargs)

    monkeypatch.setattr(agent, "open", local_open, raising=False)

    task_yaml = tmp_path / "task.yaml"
    task_yaml.write_text(
        "task_id: T001_pgid\nprompt:\n  text: hello\n",
        encoding="utf-8",
    )
    return sessions, task_yaml


def _wait_for_file(path: Path, timeout: float = 3.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            content = path.read_text(encoding="utf-8").strip()
            if content:
                return content
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {path}")


def _wait_pid_dead(pid: int, timeout: float = 0.8) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        time.sleep(0.02)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def _force_kill_pid(pid: int | None) -> None:
    if pid is None or pid <= 0:
        return
    try:
        os.kill(pid, signal.SIGKILL)
    except (ProcessLookupError, OSError):
        pass


def _write_grandchild_stub(
    tmp_path: Path,
    sessions: Path,
    gc_pid_file: Path,
    *,
    trap_sigterm_and_sleep: bool = False,
) -> Path:
    """Write a Python script simulating an openclaw CLI that spawns a grandchild."""
    stub = tmp_path / "mock_openclaw_cli.py"
    if trap_sigterm_and_sleep:
        # Grandchild ignores SIGTERM, then publishes its PID atomically.
        # Leader keeps default SIGTERM handling so it exits promptly on timeout.
        grandchild_code = (
            "import os, pathlib, signal, sys, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "target = pathlib.Path(sys.argv[1])\n"
            "tmp = target.with_suffix('.tmp')\n"
            "tmp.write_text(str(os.getpid()), encoding='utf-8')\n"
            "tmp.replace(target)\n"
            "time.sleep(30)\n"
        )
        stub.write_text(
            "import pathlib, subprocess, sys, time\n"
            f"gc_code = {grandchild_code!r}\n"
            f"pid_file = {str(gc_pid_file)!r}\n"
            "subprocess.Popen(\n"
            "    [sys.executable, '-c', gc_code, pid_file],\n"
            "    stdin=subprocess.DEVNULL,\n"
            "    stdout=subprocess.DEVNULL,\n"
            "    stderr=subprocess.DEVNULL,\n"
            ")\n"
            "target = pathlib.Path(pid_file)\n"
            "deadline = time.monotonic() + 3.0\n"
            "while not target.exists() and time.monotonic() < deadline:\n"
            "    time.sleep(0.01)\n"
            "time.sleep(30)\n",
            encoding="utf-8",
        )
    else:
        # Grandchild sleeps in the background; leader writes session & exits 0.
        grandchild_code = "import time; time.sleep(30)"
        stub.write_text(
            "import json, pathlib, subprocess, sys\n"
            f"gc_code = {grandchild_code!r}\n"
            f"pid_file = pathlib.Path({str(gc_pid_file)!r})\n"
            f"sessions = pathlib.Path({str(sessions)!r})\n"
            "gc = subprocess.Popen(\n"
            "    [sys.executable, '-c', gc_code],\n"
            "    stdin=subprocess.DEVNULL,\n"
            "    stdout=subprocess.DEVNULL,\n"
            "    stderr=subprocess.DEVNULL,\n"
            ")\n"
            "tmp = pid_file.with_suffix('.tmp')\n"
            "tmp.write_text(str(gc.pid), encoding='utf-8')\n"
            "tmp.replace(pid_file)\n"
            "sid = sys.argv[sys.argv.index('--session-id') + 1]\n"
            "(sessions / f'{sid}.jsonl').write_text('{\"type\":\"message\"}\\n', encoding='utf-8')\n"
            "print(json.dumps({'result': {'meta': {'agentMeta': {'sessionId': sid}}}}))\n",
            encoding="utf-8",
        )
    return stub


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process-group test")
class TestRealPosixProcessGroupReaping:
    @pytest.mark.parametrize("followup", [False, True])
    def test_normal_exit_kills_surviving_grandchild(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, followup: bool
    ):
        """After leader exits 0 and is reaped, surviving grandchild in its PGID is SIGKILLed."""
        sessions, task_yaml = _setup_agent_io(tmp_path, monkeypatch)
        gc_pid_file = tmp_path / "gc.pid"
        stub = _write_grandchild_stub(tmp_path, sessions, gc_pid_file)

        real_popen = subprocess.Popen

        def fake_popen(cmd, *args, **kwargs):
            return real_popen([sys.executable, str(stub), *cmd[1:]], *args, **kwargs)

        monkeypatch.setattr(agent.subprocess, "Popen", fake_popen)

        gc_pid: int | None = None
        try:
            if followup:
                result = agent._run_agent_continue("sess-exit", "next", timeout=10)
            else:
                result = agent.run_agent("sess-exit", str(task_yaml), timeout=10)

            assert result == str(sessions / "sess-exit.jsonl")
            gc_pid = int(_wait_for_file(gc_pid_file, timeout=1.0))
            assert _wait_pid_dead(gc_pid, timeout=0.8), (
                f"grandchild {gc_pid} survived normal CLI exit"
            )
        finally:
            _force_kill_pid(gc_pid)

    @pytest.mark.parametrize("followup", [False, True])
    def test_timeout_kills_sigterm_trapping_grandchild_after_leader_reap(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, followup: bool
    ):
        """When leader exits promptly on SIGTERM, finally still SIGKILLs SIGTERM-trapping grandchild."""
        sessions, task_yaml = _setup_agent_io(tmp_path, monkeypatch)
        gc_pid_file = tmp_path / "gc_timeout.pid"
        stub = _write_grandchild_stub(
            tmp_path, sessions, gc_pid_file, trap_sigterm_and_sleep=True
        )

        real_popen = subprocess.Popen

        def fake_popen(cmd, *args, **kwargs):
            return real_popen([sys.executable, str(stub), *cmd[1:]], *args, **kwargs)

        monkeypatch.setattr(agent.subprocess, "Popen", fake_popen)

        gc_pid: int | None = None
        try:
            # proc_timeout = timeout + 60 -> 1 second
            if followup:
                result = agent._run_agent_continue("sess-to", "next", timeout=-59)
            else:
                result = agent.run_agent("sess-to", str(task_yaml), timeout=-59)

            assert result == ""
            assert agent.last_agent_error() == "cli_timeout_after_1s"
            gc_pid = int(_wait_for_file(gc_pid_file, timeout=1.0))
            assert _wait_pid_dead(gc_pid, timeout=0.8), (
                f"SIGTERM-trapping grandchild {gc_pid} survived timeout cleanup"
            )
        finally:
            _force_kill_pid(gc_pid)

    def test_keyboard_interrupt_kills_group_and_reaps_leader_without_zombie(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """KeyboardInterrupt during communicate() SIGKILLs the group and reaps proc (no zombie)."""
        sessions, task_yaml = _setup_agent_io(tmp_path, monkeypatch)
        gc_pid_file = tmp_path / "gc_int.pid"
        stub = _write_grandchild_stub(
            tmp_path, sessions, gc_pid_file, trap_sigterm_and_sleep=True
        )

        real_popen = subprocess.Popen
        spawned: list[subprocess.Popen] = []

        class InterruptingPopen(real_popen):
            def communicate(self, *args, **kwargs):
                _wait_for_file(gc_pid_file, timeout=3.0)
                raise KeyboardInterrupt("simulated interrupt")

        def fake_popen(cmd, *args, **kwargs):
            proc = InterruptingPopen(
                [sys.executable, str(stub), *cmd[1:]], *args, **kwargs
            )
            spawned.append(proc)
            return proc

        monkeypatch.setattr(agent.subprocess, "Popen", fake_popen)

        gc_pid: int | None = None
        try:
            with pytest.raises(KeyboardInterrupt, match="simulated interrupt"):
                agent.run_agent("sess-int", str(task_yaml), timeout=10)

            assert len(spawned) == 1
            proc = spawned[0]
            gc_pid = int(_wait_for_file(gc_pid_file, timeout=1.0))

            # Grandchild must be dead.
            assert _wait_pid_dead(gc_pid, timeout=0.8), (
                f"grandchild {gc_pid} survived KeyboardInterrupt"
            )
            # Leader must already be reaped — not left as a zombie.
            assert proc.returncode is not None, "CLI leader left unreaped after KeyboardInterrupt"
            with pytest.raises(ChildProcessError):
                os.waitpid(proc.pid, os.WNOHANG)
        finally:
            _force_kill_pid(gc_pid)
            for proc in spawned:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, OSError):
                    pass
                try:
                    proc.wait(timeout=2)
                except (subprocess.TimeoutExpired, OSError):
                    pass


class TestKeyboardInterruptMockedReap:
    @pytest.mark.parametrize("followup", [False, True])
    def test_keyboard_interrupt_signals_captured_pgid_and_calls_wait(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, followup: bool
    ):
        """KeyboardInterrupt from communicate() SIGKILLs captured pgid, calls wait(), and re-raises."""
        _, task_yaml = _setup_agent_io(tmp_path, monkeypatch)

        state = {"reaped": False}
        wait_calls: list[dict] = []

        def fake_poll():
            return -9 if state["reaped"] else None

        def fake_wait(**kwargs):
            wait_calls.append(kwargs)
            state["reaped"] = True
            return -9

        def fake_communicate(timeout=None):
            raise KeyboardInterrupt("ctrl-c")

        proc = SimpleNamespace(
            pid=54321,
            returncode=None,
            communicate=fake_communicate,
            poll=fake_poll,
            wait=fake_wait,
            kill=MagicMock(),
            terminate=MagicMock(),
        )
        killpg_calls: list[tuple[int, int]] = []

        monkeypatch.setattr(agent.subprocess, "Popen", lambda *a, **kw: proc)
        monkeypatch.setattr(agent.os, "getpgid", lambda pid: pid, raising=False)
        monkeypatch.setattr(
            agent.os,
            "killpg",
            lambda pgid, sig: killpg_calls.append((pgid, sig)),
            raising=False,
        )

        with pytest.raises(KeyboardInterrupt, match="ctrl-c"):
            if followup:
                agent._run_agent_continue("sess-ki", "next", timeout=10)
            else:
                agent.run_agent("sess-ki", str(task_yaml), timeout=10)

        assert (54321, signal.SIGKILL) in killpg_calls
        assert len(wait_calls) == 1


class TestReapedPidAndPidReuseSafety:
    @pytest.mark.parametrize("followup", [False, True])
    @pytest.mark.parametrize("post_reap_mode", ["lookup_error", "pid_reused"])
    def test_normal_exit_uses_captured_pgid_never_post_reap_getpgid(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        followup: bool,
        post_reap_mode: str,
    ):
        """After communicate() reaps proc, finally signals captured pgid and never kills recycled 99999."""
        sessions, task_yaml = _setup_agent_io(tmp_path, monkeypatch)
        state = {"reaped": False}
        getpgid_after_reap: list[int] = []
        killpg_calls: list[tuple[int, int]] = []

        def fake_getpgid(pid: int) -> int:
            if state["reaped"]:
                getpgid_after_reap.append(pid)
                if post_reap_mode == "lookup_error":
                    raise ProcessLookupError(pid)
                return 99999
            return pid

        def fake_communicate(timeout=None):
            (sessions / "sess-reuse.jsonl").write_text("{}\n", encoding="utf-8")
            state["reaped"] = True
            return (b"", b"")

        proc = SimpleNamespace(
            pid=4242,
            returncode=0,
            communicate=fake_communicate,
            poll=lambda: 0 if state["reaped"] else None,
            wait=lambda **kw: 0,
            kill=MagicMock(),
            terminate=MagicMock(),
        )

        monkeypatch.setattr(agent.subprocess, "Popen", lambda *a, **kw: proc)
        monkeypatch.setattr(agent.os, "getpgid", fake_getpgid, raising=False)
        monkeypatch.setattr(
            agent.os,
            "killpg",
            lambda pgid, sig: killpg_calls.append((pgid, sig)),
            raising=False,
        )

        if followup:
            result = agent._run_agent_continue("sess-reuse", "next", timeout=10)
        else:
            result = agent.run_agent("sess-reuse", str(task_yaml), timeout=10)

        assert result == str(sessions / "sess-reuse.jsonl")
        assert getpgid_after_reap == []
        assert killpg_calls == [(4242, signal.SIGKILL)]
        assert all(pgid != 99999 for pgid, _ in killpg_calls)

    @pytest.mark.parametrize("followup", [False, True])
    def test_timeout_after_grace_wait_reap_never_kills_recycled_pgid(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, followup: bool
    ):
        """On timeout where wait(timeout=2) reaps leader, finally signals captured pgid, never 99999."""
        _, task_yaml = _setup_agent_io(tmp_path, monkeypatch)
        state = {"reaped": False}
        killpg_calls: list[tuple[int, int]] = []

        def fake_getpgid(pid: int) -> int:
            return 99999 if state["reaped"] else pid

        def fake_communicate(timeout=None):
            raise subprocess.TimeoutExpired(cmd=["openclaw"], timeout=timeout)

        def fake_wait(timeout=None):
            state["reaped"] = True
            return -15

        proc = SimpleNamespace(
            pid=4343,
            returncode=-15,
            communicate=fake_communicate,
            poll=lambda: -15 if state["reaped"] else None,
            wait=fake_wait,
            kill=MagicMock(),
            terminate=MagicMock(),
        )

        monkeypatch.setattr(agent.subprocess, "Popen", lambda *a, **kw: proc)
        monkeypatch.setattr(agent.os, "getpgid", fake_getpgid, raising=False)
        monkeypatch.setattr(
            agent.os,
            "killpg",
            lambda pgid, sig: killpg_calls.append((pgid, sig)),
            raising=False,
        )

        if followup:
            result = agent._run_agent_continue("sess-to-reuse", "next", timeout=10)
        else:
            result = agent.run_agent("sess-to-reuse", str(task_yaml), timeout=10)

        assert result == ""
        assert killpg_calls == [(4343, signal.SIGTERM), (4343, signal.SIGKILL)]
        assert all(pgid != 99999 for pgid, _ in killpg_calls)


class TestTerminateProcessGroupCompat:
    def test_direct_call_kills_group_when_alive(self, monkeypatch: pytest.MonkeyPatch):
        """Direct _terminate_process_group(proc) signals pgid when proc.poll() is None."""
        proc = SimpleNamespace(pid=7001, poll=lambda: None, kill=MagicMock())
        killpg_calls: list[tuple[int, int]] = []

        monkeypatch.setattr(agent.os, "getpgid", lambda pid: pid, raising=False)
        monkeypatch.setattr(
            agent.os,
            "killpg",
            lambda pgid, sig: killpg_calls.append((pgid, sig)),
            raising=False,
        )

        agent._terminate_process_group(proc)
        assert killpg_calls == [(7001, signal.SIGKILL)]
        proc.kill.assert_not_called()

    def test_direct_call_skips_getpgid_when_already_reaped(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """Direct _terminate_process_group(proc) never calls os.getpgid when proc.poll() is not None."""
        proc = SimpleNamespace(pid=7002, poll=lambda: 0, kill=MagicMock())
        getpgid = MagicMock(return_value=99999)
        killpg = MagicMock()

        monkeypatch.setattr(agent.os, "getpgid", getpgid, raising=False)
        monkeypatch.setattr(agent.os, "killpg", killpg, raising=False)

        agent._terminate_process_group(proc)
        getpgid.assert_not_called()
        killpg.assert_not_called()
        proc.kill.assert_not_called()

    def test_direct_call_non_posix_falls_back_to_proc_kill_only_when_alive(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """Without os.killpg (e.g. Windows), falls back to proc.kill() iff proc.poll() is None."""
        monkeypatch.delattr(agent.os, "killpg", raising=False)
        monkeypatch.delattr(agent.os, "getpgid", raising=False)

        alive_proc = SimpleNamespace(pid=7003, poll=lambda: None, kill=MagicMock())
        agent._terminate_process_group(alive_proc)
        alive_proc.kill.assert_called_once_with()

        reaped_proc = SimpleNamespace(pid=7004, poll=lambda: 0, kill=MagicMock())
        agent._terminate_process_group(reaped_proc)
        reaped_proc.kill.assert_not_called()

    def test_non_posix_timeout_falls_back_to_terminate_and_kill(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """Without os.killpg/getpgid, timeout uses proc.terminate() then proc.kill() cleanly."""
        _, task_yaml = _setup_agent_io(tmp_path, monkeypatch)
        monkeypatch.delattr(agent.os, "killpg", raising=False)
        monkeypatch.delattr(agent.os, "getpgid", raising=False)

        state = {"alive": True}
        events: list[str] = []

        def fake_communicate(timeout=None):
            raise subprocess.TimeoutExpired(cmd=["openclaw"], timeout=timeout)

        def fake_terminate():
            events.append("terminate")

        def fake_kill():
            events.append("kill")

        wait_count = {"n": 0}

        def fake_wait(timeout=None):
            wait_count["n"] += 1
            if wait_count["n"] == 1:
                raise subprocess.TimeoutExpired(cmd=["openclaw"], timeout=timeout)
            state["alive"] = False
            return -9

        proc = SimpleNamespace(
            pid=7005,
            returncode=-9,
            communicate=fake_communicate,
            poll=lambda: None if state["alive"] else -9,
            wait=fake_wait,
            terminate=fake_terminate,
            kill=fake_kill,
        )
        monkeypatch.setattr(agent.subprocess, "Popen", lambda *a, **kw: proc)

        result = agent.run_agent("sess-win", str(task_yaml), timeout=10)
        assert result == ""
        assert agent.last_agent_error() == "cli_timeout_after_70s"
        assert events == ["terminate", "kill"]
