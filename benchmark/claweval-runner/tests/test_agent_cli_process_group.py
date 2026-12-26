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

"""Ownership-retaining CLI process-group lifecycle and grandchild-reaping tests.

Covers the complete process-group lifetime contract in ``ce_runner.agent``:
1. Retaining child ownership via non-reaping ``os.waitid(..., WNOWAIT)`` until
   final process-group ``SIGKILL`` completes, then reaping afterward so
   ``proc.pid`` and its PGID cannot be recycled before signaling ends.
2. Strict mock lifecycle ordering tests asserting exact wait -> signal -> reap
   sequences and zero signals after ownership ends across normal exit, graceful
   timeout, stubborn timeout, interruption, external-reap loss, BSD/macOS zombie
   ``getpgid`` fallback, and ``communicate()`` fallback paths.
3. Real POSIX subprocess tests verifying surviving grandchildren are killed
   while the leader is still unreaped, exit statuses are preserved, and no
   zombie leader remains on normal exit, timeout, or ``KeyboardInterrupt``.
4. Direct ``_terminate_process_group(proc)`` safety (never signaling after
   reaping, never calling ``poll()`` on an unreaped ``Popen``, and non-POSIX
   fallback).
"""

from __future__ import annotations

import errno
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

_SIGKILL = getattr(signal, "SIGKILL", 9)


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


class _FakeClock:
    def __init__(self) -> None:
        self.now = 100.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class _OwnedFakePopen(subprocess.Popen):
    """Lightweight Popen subclass that models unreaped ownership and reaping."""

    def __init__(
        self,
        pid: int,
        events: list[tuple],
        state: dict[str, bool],
        signals_after_ownership: list[tuple],
        *,
        exit_code: int = 0,
        communicate_impl=None,
        wait_impl=None,
    ) -> None:
        # Intentionally bypass subprocess.Popen.__init__ (no OS spawn).
        self.pid = pid
        self.stdin = None
        self.stdout = None
        self.stderr = None
        self.returncode = None
        self._events = events
        self._state = state
        self._signals_after_ownership = signals_after_ownership
        self._exit_code = exit_code
        self._communicate_impl = communicate_impl
        self._wait_impl = wait_impl
        self.poll_calls = 0

    def poll(self):
        self.poll_calls += 1
        self._events.append(("poll", self._state["owned"]))
        return self.returncode

    def wait(self, timeout=None):
        if self._wait_impl is not None:
            return self._wait_impl(self, timeout=timeout)
        self._events.append(("reap", self.pid))
        self._state["owned"] = False
        self.returncode = self._exit_code
        return self.returncode

    def communicate(self, input=None, timeout=None):
        if self._communicate_impl is not None:
            return self._communicate_impl(self, timeout=timeout)
        self._events.append(("communicate_reap", self.pid))
        self._state["owned"] = False
        self.returncode = self._exit_code
        return (None, None)

    def terminate(self):
        if not self._state["owned"]:
            self._signals_after_ownership.append(("terminate", self.pid))
        self._events.append(("proc_terminate", self.pid))

    def kill(self):
        if not self._state["owned"]:
            self._signals_after_ownership.append(("kill", self.pid))
        self._events.append(("proc_kill", self.pid))

    def __del__(self):
        # Avoid Popen.__del__ warning/cleanup on a mock instance.
        pass


def _install_posix_primitives(
    monkeypatch: pytest.MonkeyPatch,
    *,
    pid: int,
    events: list[tuple],
    state: dict[str, bool],
    signals_after_ownership: list[tuple],
    waitid_impl,
    getpgid_impl=None,
) -> _FakeClock:
    """Patch POSIX waitid/getpgid/killpg and monotonic clock for lifecycle tests."""
    clock = _FakeClock()
    monkeypatch.setattr(agent.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(agent.time, "sleep", clock.sleep)
    monkeypatch.setattr(agent.os, "P_PID", 1, raising=False)
    monkeypatch.setattr(agent.os, "WEXITED", 4, raising=False)
    monkeypatch.setattr(agent.os, "WNOWAIT", 0x01000000, raising=False)
    monkeypatch.setattr(agent.os, "WNOHANG", 1, raising=False)
    monkeypatch.setattr(agent.os, "waitid", waitid_impl, raising=False)

    def fake_getpgid(target_pid: int) -> int:
        if not state["owned"]:
            signals_after_ownership.append(("getpgid", target_pid))
            return 99999
        events.append(("getpgid", target_pid))
        if getpgid_impl is not None:
            return getpgid_impl(target_pid)
        return target_pid

    def fake_killpg(pgid: int, sig: int) -> None:
        if not state["owned"]:
            signals_after_ownership.append(("killpg", pgid, sig))
        events.append(("killpg", pgid, sig))

    monkeypatch.setattr(agent, "_SIGKILL", _SIGKILL)
    monkeypatch.setattr(agent.os, "getpgid", fake_getpgid, raising=False)
    monkeypatch.setattr(agent.os, "killpg", fake_killpg, raising=False)
    return clock


def _run_turn(followup: bool, session_id: str, task_yaml: Path, timeout: int = 10) -> str:
    if followup:
        return agent._run_agent_continue(session_id, "next", timeout=timeout)
    return agent.run_agent(session_id, str(task_yaml), timeout=timeout)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process-group test")
class TestRealPosixProcessGroupReaping:
    @pytest.mark.parametrize("followup", [False, True])
    def test_normal_exit_kills_surviving_grandchild_while_leader_unreaped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, followup: bool
    ):
        """Leader stays unreaped in the kernel during final SIGKILL, then is reaped cleanly."""
        sessions, task_yaml = _setup_agent_io(tmp_path, monkeypatch)
        gc_pid_file = tmp_path / "gc.pid"
        stub = _write_grandchild_stub(tmp_path, sessions, gc_pid_file)

        real_popen = subprocess.Popen
        real_killpg = os.killpg
        spawned: list[subprocess.Popen] = []
        sigkill_observations: list[tuple[bool, int]] = []
        signals_after_reap: list[tuple[int, int]] = []

        def fake_popen(cmd, *args, **kwargs):
            proc = real_popen([sys.executable, str(stub), *cmd[1:]], *args, **kwargs)
            spawned.append(proc)
            return proc

        def checked_killpg(pgid: int, sig: int) -> None:
            proc = spawned[-1]
            if proc.returncode is not None:
                signals_after_reap.append((pgid, sig))
            else:
                res = os.waitid(
                    os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG
                )
                sigkill_observations.append((res is not None, proc.pid))
            real_killpg(pgid, sig)

        monkeypatch.setattr(agent.subprocess, "Popen", fake_popen)
        monkeypatch.setattr(agent.os, "killpg", checked_killpg)

        gc_pid: int | None = None
        try:
            result = _run_turn(followup, "sess-exit", task_yaml, timeout=10)

            assert result == str(sessions / "sess-exit.jsonl")
            assert len(spawned) == 1
            proc = spawned[0]
            assert proc.returncode == 0
            assert signals_after_reap == []
            assert sigkill_observations == [(True, proc.pid)]
            with pytest.raises(ChildProcessError):
                os.waitpid(proc.pid, os.WNOHANG)

            gc_pid = int(_wait_for_file(gc_pid_file, timeout=1.0))
            assert _wait_pid_dead(gc_pid, timeout=0.8), (
                f"grandchild {gc_pid} survived normal CLI exit"
            )
        finally:
            _force_kill_pid(gc_pid)

    @pytest.mark.parametrize("followup", [False, True])
    def test_timeout_kills_sigterm_trapping_grandchild_before_leader_reap(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, followup: bool
    ):
        """When leader exits promptly on SIGTERM, it stays unreaped until final SIGKILL kills grandchild."""
        sessions, task_yaml = _setup_agent_io(tmp_path, monkeypatch)
        gc_pid_file = tmp_path / "gc_timeout.pid"
        stub = _write_grandchild_stub(
            tmp_path, sessions, gc_pid_file, trap_sigterm_and_sleep=True
        )

        real_popen = subprocess.Popen
        real_killpg = os.killpg
        spawned: list[subprocess.Popen] = []
        signals_sent: list[tuple[int, bool]] = []

        def fake_popen(cmd, *args, **kwargs):
            proc = real_popen([sys.executable, str(stub), *cmd[1:]], *args, **kwargs)
            spawned.append(proc)
            return proc

        def checked_killpg(pgid: int, sig: int) -> None:
            proc = spawned[-1]
            signals_sent.append((sig, proc.returncode is None))
            real_killpg(pgid, sig)

        monkeypatch.setattr(agent.subprocess, "Popen", fake_popen)
        monkeypatch.setattr(agent.os, "killpg", checked_killpg)

        gc_pid: int | None = None
        try:
            # proc_timeout = timeout + 60 -> 1 second
            result = _run_turn(followup, "sess-to", task_yaml, timeout=-59)

            assert result == ""
            assert agent.last_agent_error() == "cli_timeout_after_1s"
            assert signals_sent == [
                (signal.SIGTERM, True),
                (signal.SIGKILL, True),
            ]
            proc = spawned[0]
            assert proc.returncode is not None
            with pytest.raises(ChildProcessError):
                os.waitpid(proc.pid, os.WNOHANG)

            gc_pid = int(_wait_for_file(gc_pid_file, timeout=1.0))
            assert _wait_pid_dead(gc_pid, timeout=0.8), (
                f"SIGTERM-trapping grandchild {gc_pid} survived timeout cleanup"
            )
        finally:
            _force_kill_pid(gc_pid)

    def test_keyboard_interrupt_kills_group_and_reaps_leader_without_zombie(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """KeyboardInterrupt during waitid SIGKILLs the group while owned and reaps proc (no zombie)."""
        sessions, task_yaml = _setup_agent_io(tmp_path, monkeypatch)
        gc_pid_file = tmp_path / "gc_int.pid"
        stub = _write_grandchild_stub(
            tmp_path, sessions, gc_pid_file, trap_sigterm_and_sleep=True
        )

        real_popen = subprocess.Popen
        real_waitid = os.waitid
        spawned: list[subprocess.Popen] = []

        def fake_popen(cmd, *args, **kwargs):
            proc = real_popen([sys.executable, str(stub), *cmd[1:]], *args, **kwargs)
            spawned.append(proc)
            return proc

        interrupted = {"raised": False}

        def interrupting_waitid(idtype, pid, options):
            if not interrupted["raised"]:
                _wait_for_file(gc_pid_file, timeout=3.0)
                interrupted["raised"] = True
                raise KeyboardInterrupt("simulated interrupt")
            return real_waitid(idtype, pid, options)

        monkeypatch.setattr(agent.subprocess, "Popen", fake_popen)
        monkeypatch.setattr(agent.os, "waitid", interrupting_waitid)

        gc_pid: int | None = None
        try:
            with pytest.raises(KeyboardInterrupt, match="simulated interrupt"):
                agent.run_agent("sess-int", str(task_yaml), timeout=10)

            assert len(spawned) == 1
            proc = spawned[0]
            gc_pid = int(_wait_for_file(gc_pid_file, timeout=1.0))

            assert _wait_pid_dead(gc_pid, timeout=0.8), (
                f"grandchild {gc_pid} survived KeyboardInterrupt"
            )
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


class TestOwnershipLifecycleOrdering:
    """Mock lifecycle tests asserting strict wait -> signal -> reap ordering
    and that zero signals are sent after ownership ends."""

    @pytest.mark.parametrize("followup", [False, True])
    def test_normal_exit_signals_while_owned_then_reaps_with_zero_post_reap_signals(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, followup: bool
    ):
        sessions, task_yaml = _setup_agent_io(tmp_path, monkeypatch)
        events: list[tuple] = []
        state = {"owned": True}
        signals_after_ownership: list[tuple] = []

        def fake_waitid(idtype, pid, flags):
            assert state["owned"]
            assert flags & agent.os.WNOWAIT
            events.append(("wait_unreaped", pid, "exited"))
            (sessions / "sess-norm.jsonl").write_text("{}\n", encoding="utf-8")
            return SimpleNamespace(si_pid=pid)

        _install_posix_primitives(
            monkeypatch,
            pid=4242,
            events=events,
            state=state,
            signals_after_ownership=signals_after_ownership,
            waitid_impl=fake_waitid,
        )
        proc = _OwnedFakePopen(4242, events, state, signals_after_ownership, exit_code=0)
        monkeypatch.setattr(agent.subprocess, "Popen", lambda *a, **kw: proc)

        result = _run_turn(followup, "sess-norm", task_yaml, timeout=10)

        assert result == str(sessions / "sess-norm.jsonl")
        assert events == [
            ("wait_unreaped", 4242, "exited"),
            ("getpgid", 4242),
            ("killpg", 4242, _SIGKILL),
            ("reap", 4242),
        ]
        assert proc.poll_calls == 0
        assert not state["owned"]
        assert signals_after_ownership == []

    @pytest.mark.parametrize("followup", [False, True])
    def test_timeout_leader_exits_on_sigterm_signals_sigkill_before_reap(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, followup: bool
    ):
        _, task_yaml = _setup_agent_io(tmp_path, monkeypatch)
        events: list[tuple] = []
        state = {"owned": True}
        signals_after_ownership: list[tuple] = []
        phase = {"sigterm_seen": False, "logged_primary": False}

        def fake_waitid(idtype, pid, flags):
            assert state["owned"]
            assert flags & agent.os.WNOWAIT
            if phase["sigterm_seen"]:
                events.append(("wait_unreaped", pid, "grace_exited"))
                return SimpleNamespace(si_pid=pid)
            if not phase["logged_primary"]:
                events.append(("wait_unreaped", pid, "primary_timeout"))
                phase["logged_primary"] = True
            return None

        _install_posix_primitives(
            monkeypatch,
            pid=4343,
            events=events,
            state=state,
            signals_after_ownership=signals_after_ownership,
            waitid_impl=fake_waitid,
        )
        orig_killpg = agent.os.killpg

        def track_sigterm(pgid: int, sig: int) -> None:
            if sig == signal.SIGTERM:
                phase["sigterm_seen"] = True
            orig_killpg(pgid, sig)

        monkeypatch.setattr(agent.os, "killpg", track_sigterm)
        proc = _OwnedFakePopen(4343, events, state, signals_after_ownership, exit_code=-15)
        monkeypatch.setattr(agent.subprocess, "Popen", lambda *a, **kw: proc)

        result = _run_turn(followup, "sess-to-grace", task_yaml, timeout=-59)

        assert result == ""
        assert agent.last_agent_error() == "cli_timeout_after_1s"
        assert events == [
            ("wait_unreaped", 4343, "primary_timeout"),
            ("getpgid", 4343),
            ("killpg", 4343, signal.SIGTERM),
            ("wait_unreaped", 4343, "grace_exited"),
            ("getpgid", 4343),
            ("killpg", 4343, _SIGKILL),
            ("reap", 4343),
        ]
        assert proc.poll_calls == 0
        assert not state["owned"]
        assert signals_after_ownership == []

    @pytest.mark.parametrize("followup", [False, True])
    def test_timeout_leader_ignores_sigterm_escalates_before_reap(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, followup: bool
    ):
        _, task_yaml = _setup_agent_io(tmp_path, monkeypatch)
        events: list[tuple] = []
        state = {"owned": True}
        signals_after_ownership: list[tuple] = []
        phase = {"sigterm_seen": False, "logged_primary": False, "logged_grace": False}

        def fake_waitid(idtype, pid, flags):
            assert state["owned"]
            assert flags & agent.os.WNOWAIT
            if phase["sigterm_seen"]:
                if not phase["logged_grace"]:
                    events.append(("wait_unreaped", pid, "grace_timeout"))
                    phase["logged_grace"] = True
            elif not phase["logged_primary"]:
                events.append(("wait_unreaped", pid, "primary_timeout"))
                phase["logged_primary"] = True
            return None

        _install_posix_primitives(
            monkeypatch,
            pid=4444,
            events=events,
            state=state,
            signals_after_ownership=signals_after_ownership,
            waitid_impl=fake_waitid,
        )
        orig_killpg = agent.os.killpg

        def track_sigterm(pgid: int, sig: int) -> None:
            if sig == signal.SIGTERM:
                phase["sigterm_seen"] = True
            orig_killpg(pgid, sig)

        monkeypatch.setattr(agent.os, "killpg", track_sigterm)
        proc = _OwnedFakePopen(4444, events, state, signals_after_ownership, exit_code=-9)
        monkeypatch.setattr(agent.subprocess, "Popen", lambda *a, **kw: proc)

        result = _run_turn(followup, "sess-to-hard", task_yaml, timeout=-59)

        assert result == ""
        assert agent.last_agent_error() == "cli_timeout_after_1s"
        assert events == [
            ("wait_unreaped", 4444, "primary_timeout"),
            ("getpgid", 4444),
            ("killpg", 4444, signal.SIGTERM),
            ("wait_unreaped", 4444, "grace_timeout"),
            ("getpgid", 4444),
            ("killpg", 4444, _SIGKILL),
            ("reap", 4444),
        ]
        assert proc.poll_calls == 0
        assert not state["owned"]
        assert signals_after_ownership == []

    @pytest.mark.parametrize("followup", [False, True])
    @pytest.mark.parametrize("interrupt_stage", ["primary", "grace"])
    def test_keyboard_interrupt_signals_sigkill_before_reap(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        followup: bool,
        interrupt_stage: str,
    ):
        _, task_yaml = _setup_agent_io(tmp_path, monkeypatch)
        events: list[tuple] = []
        state = {"owned": True}
        signals_after_ownership: list[tuple] = []
        phase = {"sigterm_seen": False, "logged_primary": False}

        def fake_waitid(idtype, pid, flags):
            assert state["owned"]
            if interrupt_stage == "primary":
                events.append(("wait_unreaped", pid, "interrupt"))
                raise KeyboardInterrupt("ctrl-c")
            if phase["sigterm_seen"]:
                events.append(("wait_unreaped", pid, "grace_interrupt"))
                raise KeyboardInterrupt("ctrl-c-grace")
            if not phase["logged_primary"]:
                events.append(("wait_unreaped", pid, "primary_timeout"))
                phase["logged_primary"] = True
            return None

        _install_posix_primitives(
            monkeypatch,
            pid=54321,
            events=events,
            state=state,
            signals_after_ownership=signals_after_ownership,
            waitid_impl=fake_waitid,
        )
        orig_killpg = agent.os.killpg

        def track_sigterm(pgid: int, sig: int) -> None:
            if sig == signal.SIGTERM:
                phase["sigterm_seen"] = True
            orig_killpg(pgid, sig)

        monkeypatch.setattr(agent.os, "killpg", track_sigterm)
        proc = _OwnedFakePopen(54321, events, state, signals_after_ownership, exit_code=-9)
        monkeypatch.setattr(agent.subprocess, "Popen", lambda *a, **kw: proc)

        with pytest.raises(KeyboardInterrupt, match="ctrl-c"):
            _run_turn(followup, "sess-ki", task_yaml, timeout=-59)

        if interrupt_stage == "primary":
            assert events == [
                ("wait_unreaped", 54321, "interrupt"),
                ("getpgid", 54321),
                ("killpg", 54321, _SIGKILL),
                ("reap", 54321),
            ]
        else:
            assert events == [
                ("wait_unreaped", 54321, "primary_timeout"),
                ("getpgid", 54321),
                ("killpg", 54321, signal.SIGTERM),
                ("wait_unreaped", 54321, "grace_interrupt"),
                ("getpgid", 54321),
                ("killpg", 54321, _SIGKILL),
                ("reap", 54321),
            ]
        assert not state["owned"]
        assert signals_after_ownership == []

    def test_bsd_macos_zombie_getpgid_esrch_still_kills_owned_session_group_before_reap(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """If getpgid raises ProcessLookupError on an unreaped zombie (BSD/macOS),
        waitid confirms zombie ownership and killpg targets proc.pid before reap."""
        sessions, task_yaml = _setup_agent_io(tmp_path, monkeypatch)
        events: list[tuple] = []
        state = {"owned": True}
        signals_after_ownership: list[tuple] = []

        def fake_waitid(idtype, pid, flags):
            assert state["owned"]
            events.append(("wait_unreaped", pid, "zombie"))
            (sessions / "sess-bsd.jsonl").write_text("{}\n", encoding="utf-8")
            return SimpleNamespace(si_pid=pid)

        def zombie_esrch_getpgid(pid: int) -> int:
            raise ProcessLookupError(pid)

        _install_posix_primitives(
            monkeypatch,
            pid=6161,
            events=events,
            state=state,
            signals_after_ownership=signals_after_ownership,
            waitid_impl=fake_waitid,
            getpgid_impl=zombie_esrch_getpgid,
        )
        proc = _OwnedFakePopen(6161, events, state, signals_after_ownership, exit_code=0)
        monkeypatch.setattr(agent.subprocess, "Popen", lambda *a, **kw: proc)

        result = agent.run_agent("sess-bsd", str(task_yaml), timeout=10)

        assert result == str(sessions / "sess-bsd.jsonl")
        assert events == [
            ("wait_unreaped", 6161, "zombie"),
            ("getpgid", 6161),
            ("wait_unreaped", 6161, "zombie"),
            ("killpg", 6161, _SIGKILL),
            ("reap", 6161),
        ]
        assert not state["owned"]
        assert signals_after_ownership == []

    @pytest.mark.parametrize("loss_stage", ["primary", "grace"])
    def test_external_reap_echild_sends_no_signal_after_ownership_ends(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, loss_stage: str
    ):
        """When waitid raises ChildProcessError (ownership lost), no further signal is sent."""
        _, task_yaml = _setup_agent_io(tmp_path, monkeypatch)
        events: list[tuple] = []
        state = {"owned": True}
        signals_after_ownership: list[tuple] = []
        phase = {"sigterm_seen": False}

        def fake_waitid(idtype, pid, flags):
            if loss_stage == "primary":
                state["owned"] = False
                events.append(("wait_echild", pid))
                raise ChildProcessError(errno.ECHILD, "No child processes")
            if phase["sigterm_seen"]:
                state["owned"] = False
                events.append(("grace_echild", pid))
                raise ChildProcessError(errno.ECHILD, "No child processes")
            return None

        _install_posix_primitives(
            monkeypatch,
            pid=6262,
            events=events,
            state=state,
            signals_after_ownership=signals_after_ownership,
            waitid_impl=fake_waitid,
        )
        orig_killpg = agent.os.killpg

        def track_sigterm(pgid: int, sig: int) -> None:
            if sig == signal.SIGTERM:
                phase["sigterm_seen"] = True
            orig_killpg(pgid, sig)

        monkeypatch.setattr(agent.os, "killpg", track_sigterm)
        proc = _OwnedFakePopen(6262, events, state, signals_after_ownership, exit_code=0)
        monkeypatch.setattr(agent.subprocess, "Popen", lambda *a, **kw: proc)

        agent.run_agent("sess-echild", str(task_yaml), timeout=-59)

        if loss_stage == "primary":
            assert events == [("wait_echild", 6262)]
        else:
            assert events == [
                ("getpgid", 6262),
                ("killpg", 6262, signal.SIGTERM),
                ("grace_echild", 6262),
            ]
        assert signals_after_ownership == []

    def test_already_reaped_proc_before_wait_sends_zero_signals(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """If proc is already reaped before _wait_agent_cli runs, zero signals are sent."""
        events: list[tuple] = []
        state = {"owned": False}
        signals_after_ownership: list[tuple] = []

        _install_posix_primitives(
            monkeypatch,
            pid=6363,
            events=events,
            state=state,
            signals_after_ownership=signals_after_ownership,
            waitid_impl=lambda *a: pytest.fail("waitid should not be called on reaped proc"),
        )
        proc = _OwnedFakePopen(6363, events, state, signals_after_ownership, exit_code=0)
        proc.returncode = 0

        timed_out = agent._wait_agent_cli(proc, 10, "Agent process")

        assert timed_out is False
        assert signals_after_ownership == []
        assert all(ev[0] not in ("getpgid", "killpg", "proc_terminate", "proc_kill") for ev in events)


class TestFallbackLifecycleNeverSignalsAfterOwnershipEnds:
    """When waitid(WNOWAIT) is unavailable (or rejected with ENOSYS), communicate()
    or wait() ends ownership and zero signals are sent afterward."""

    @pytest.mark.parametrize("mode", ["no_waitid", "waitid_enosys"])
    def test_fallback_normal_exit_sends_zero_signals_after_communicate_reap(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
    ):
        sessions, task_yaml = _setup_agent_io(tmp_path, monkeypatch)
        events: list[tuple] = []
        state = {"owned": True}
        signals_after_ownership: list[tuple] = []

        if mode == "no_waitid":
            monkeypatch.delattr(agent.os, "waitid", raising=False)
        else:
            monkeypatch.setattr(agent.os, "P_PID", 1, raising=False)
            monkeypatch.setattr(agent.os, "WEXITED", 4, raising=False)
            monkeypatch.setattr(agent.os, "WNOWAIT", 0x01000000, raising=False)
            monkeypatch.setattr(agent.os, "WNOHANG", 1, raising=False)

            def enosys_waitid(*args):
                events.append(("waitid_enosys",))
                raise OSError(errno.ENOSYS, "Function not implemented")

            monkeypatch.setattr(agent.os, "waitid", enosys_waitid, raising=False)

        def fake_getpgid(pid: int) -> int:
            if not state["owned"]:
                signals_after_ownership.append(("getpgid", pid))
            events.append(("getpgid", pid))
            return pid

        def fake_killpg(pgid: int, sig: int) -> None:
            if not state["owned"]:
                signals_after_ownership.append(("killpg", pgid, sig))
            events.append(("killpg", pgid, sig))

        monkeypatch.setattr(agent.os, "getpgid", fake_getpgid, raising=False)
        monkeypatch.setattr(agent.os, "killpg", fake_killpg, raising=False)

        def fake_communicate(self, timeout=None):
            (sessions / "sess-fb.jsonl").write_text("{}\n", encoding="utf-8")
            events.append(("communicate_reap", self.pid))
            state["owned"] = False
            self.returncode = 0
            return (None, None)

        proc = _OwnedFakePopen(
            7101,
            events,
            state,
            signals_after_ownership,
            communicate_impl=fake_communicate,
        )
        monkeypatch.setattr(agent.subprocess, "Popen", lambda *a, **kw: proc)

        result = agent.run_agent("sess-fb", str(task_yaml), timeout=10)

        assert result == str(sessions / "sess-fb.jsonl")
        expected = (
            [("communicate_reap", 7101)]
            if mode == "no_waitid"
            else [("waitid_enosys",), ("communicate_reap", 7101)]
        )
        assert events == expected
        assert not state["owned"]
        assert signals_after_ownership == []

    @pytest.mark.parametrize("grace_exits", [True, False])
    def test_fallback_timeout_never_signals_after_reap(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, grace_exits: bool
    ):
        _, task_yaml = _setup_agent_io(tmp_path, monkeypatch)
        monkeypatch.delattr(agent.os, "waitid", raising=False)
        events: list[tuple] = []
        state = {"owned": True}
        signals_after_ownership: list[tuple] = []

        def fake_getpgid(pid: int) -> int:
            if not state["owned"]:
                signals_after_ownership.append(("getpgid", pid))
            events.append(("getpgid", pid))
            return pid

        def fake_killpg(pgid: int, sig: int) -> None:
            if not state["owned"]:
                signals_after_ownership.append(("killpg", pgid, sig))
            events.append(("killpg", pgid, sig))

        monkeypatch.setattr(agent.os, "getpgid", fake_getpgid, raising=False)
        monkeypatch.setattr(agent.os, "killpg", fake_killpg, raising=False)

        def fake_communicate(self, timeout=None):
            events.append(("communicate_timeout", self.pid))
            raise subprocess.TimeoutExpired(cmd=["openclaw"], timeout=timeout)

        wait_calls = {"n": 0}

        def fake_wait(self, timeout=None):
            wait_calls["n"] += 1
            if not grace_exits and wait_calls["n"] == 1:
                events.append(("grace_wait_timeout", self.pid))
                raise subprocess.TimeoutExpired(cmd=["openclaw"], timeout=timeout)
            events.append(("reap", self.pid))
            state["owned"] = False
            self.returncode = -15 if grace_exits else -9
            return self.returncode

        proc = _OwnedFakePopen(
            7102,
            events,
            state,
            signals_after_ownership,
            communicate_impl=fake_communicate,
            wait_impl=fake_wait,
        )
        monkeypatch.setattr(agent.subprocess, "Popen", lambda *a, **kw: proc)

        result = agent.run_agent("sess-fb-to", str(task_yaml), timeout=10)

        assert result == ""
        assert agent.last_agent_error() == "cli_timeout_after_70s"
        if grace_exits:
            assert events == [
                ("communicate_timeout", 7102),
                ("getpgid", 7102),
                ("killpg", 7102, signal.SIGTERM),
                ("reap", 7102),
            ]
        else:
            assert events == [
                ("communicate_timeout", 7102),
                ("getpgid", 7102),
                ("killpg", 7102, signal.SIGTERM),
                ("grace_wait_timeout", 7102),
                ("getpgid", 7102),
                ("killpg", 7102, _SIGKILL),
                ("reap", 7102),
            ]
        assert not state["owned"]
        assert signals_after_ownership == []

    def test_fallback_keyboard_interrupt_kills_while_owned_then_reaps(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        _, task_yaml = _setup_agent_io(tmp_path, monkeypatch)
        monkeypatch.delattr(agent.os, "waitid", raising=False)
        events: list[tuple] = []
        state = {"owned": True}
        signals_after_ownership: list[tuple] = []

        def fake_getpgid(pid: int) -> int:
            if not state["owned"]:
                signals_after_ownership.append(("getpgid", pid))
            events.append(("getpgid", pid))
            return pid

        def fake_killpg(pgid: int, sig: int) -> None:
            if not state["owned"]:
                signals_after_ownership.append(("killpg", pgid, sig))
            events.append(("killpg", pgid, sig))

        monkeypatch.setattr(agent.os, "getpgid", fake_getpgid, raising=False)
        monkeypatch.setattr(agent.os, "killpg", fake_killpg, raising=False)

        def fake_communicate(self, timeout=None):
            events.append(("communicate_interrupt", self.pid))
            raise KeyboardInterrupt("ctrl-c")

        proc = _OwnedFakePopen(
            7103,
            events,
            state,
            signals_after_ownership,
            exit_code=-9,
            communicate_impl=fake_communicate,
        )
        monkeypatch.setattr(agent.subprocess, "Popen", lambda *a, **kw: proc)

        with pytest.raises(KeyboardInterrupt, match="ctrl-c"):
            agent.run_agent("sess-fb-ki", str(task_yaml), timeout=10)

        assert events == [
            ("communicate_interrupt", 7103),
            ("getpgid", 7103),
            ("killpg", 7103, _SIGKILL),
            ("reap", 7103),
        ]
        assert not state["owned"]
        assert signals_after_ownership == []

    def test_non_posix_timeout_uses_terminate_and_kill_only_while_owned(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """Without os.waitid/killpg/getpgid (Windows), terminate/kill run only before reap."""
        _, task_yaml = _setup_agent_io(tmp_path, monkeypatch)
        monkeypatch.delattr(agent.os, "waitid", raising=False)
        monkeypatch.delattr(agent.os, "killpg", raising=False)
        monkeypatch.delattr(agent.os, "getpgid", raising=False)

        events: list[tuple] = []
        state = {"owned": True}
        signals_after_ownership: list[tuple] = []

        def fake_communicate(self, timeout=None):
            raise subprocess.TimeoutExpired(cmd=["openclaw"], timeout=timeout)

        wait_count = {"n": 0}

        def fake_wait(self, timeout=None):
            wait_count["n"] += 1
            if wait_count["n"] == 1:
                raise subprocess.TimeoutExpired(cmd=["openclaw"], timeout=timeout)
            events.append(("reap", self.pid))
            state["owned"] = False
            self.returncode = -9
            return -9

        proc = _OwnedFakePopen(
            7005,
            events,
            state,
            signals_after_ownership,
            communicate_impl=fake_communicate,
            wait_impl=fake_wait,
        )
        monkeypatch.setattr(agent.subprocess, "Popen", lambda *a, **kw: proc)

        result = agent.run_agent("sess-win", str(task_yaml), timeout=10)
        assert result == ""
        assert agent.last_agent_error() == "cli_timeout_after_70s"
        assert events == [
            ("proc_terminate", 7005),
            ("proc_kill", 7005),
            ("reap", 7005),
        ]
        assert not state["owned"]
        assert signals_after_ownership == []


class TestTerminateProcessGroupCompat:
    def test_direct_call_kills_owned_popen_without_calling_poll(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """Direct _terminate_process_group(popen) never calls poll() (avoiding premature zombie reap)."""
        events: list[tuple] = []
        state = {"owned": True}
        signals_after_ownership: list[tuple] = []
        proc = _OwnedFakePopen(7000, events, state, signals_after_ownership)
        killpg_calls: list[tuple[int, int]] = []

        monkeypatch.setattr(agent.os, "getpgid", lambda pid: pid, raising=False)
        monkeypatch.setattr(
            agent.os,
            "killpg",
            lambda pgid, sig: killpg_calls.append((pgid, sig)),
            raising=False,
        )

        agent._terminate_process_group(proc)
        assert killpg_calls == [(7000, _SIGKILL)]
        assert proc.poll_calls == 0

    def test_direct_call_kills_group_when_duck_typed_alive(
        self, monkeypatch: pytest.MonkeyPatch
    ):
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
        assert killpg_calls == [(7001, _SIGKILL)]
        proc.kill.assert_not_called()

    def test_direct_call_sends_nothing_once_already_reaped(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """Direct _terminate_process_group(proc) never calls getpgid/killpg/kill after reap."""
        getpgid = MagicMock(return_value=99999)
        killpg = MagicMock()
        monkeypatch.setattr(agent.os, "getpgid", getpgid, raising=False)
        monkeypatch.setattr(agent.os, "killpg", killpg, raising=False)

        reaped_duck = SimpleNamespace(pid=7002, poll=lambda: 0, kill=MagicMock())
        agent._terminate_process_group(reaped_duck)

        reaped_popen = _OwnedFakePopen(7006, [], {"owned": False}, [])
        reaped_popen.returncode = 0
        agent._terminate_process_group(reaped_popen)

        getpgid.assert_not_called()
        killpg.assert_not_called()
        reaped_duck.kill.assert_not_called()

    def test_direct_call_non_posix_falls_back_to_proc_kill_only_when_owned(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """Without os.killpg (e.g. Windows), falls back to proc.kill() iff unreaped."""
        monkeypatch.delattr(agent.os, "killpg", raising=False)
        monkeypatch.delattr(agent.os, "getpgid", raising=False)

        alive_proc = SimpleNamespace(pid=7003, poll=lambda: None, kill=MagicMock())
        agent._terminate_process_group(alive_proc)
        alive_proc.kill.assert_called_once_with()

        reaped_proc = SimpleNamespace(pid=7004, poll=lambda: 0, kill=MagicMock())
        agent._terminate_process_group(reaped_proc)
        reaped_proc.kill.assert_not_called()
