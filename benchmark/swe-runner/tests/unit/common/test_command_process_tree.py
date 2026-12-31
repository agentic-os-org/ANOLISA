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

"""Regression tests for POSIX process-group isolation and process-tree teardown in run_command."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from swe_runner.agents.openclaw.client import _partial_output
from swe_runner.common import commands
from swe_runner.common.commands import CommandExecutionError, run_command


def _wait_for_json(path: Path, *, timeout: float = 3.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            text = path.read_text(encoding="utf-8").strip()
            if text:
                data = json.loads(text)
                assert isinstance(data, dict)
                return data
        time.sleep(0.01)
    raise AssertionError(f"Timed out waiting for metadata file {path}")


def _wait_pid_dead(pid: int, *, timeout: float = 1.0) -> bool:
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
    except PermissionError:
        return False
    return False


def _force_kill_pid(pid: int | None) -> None:
    if pid is None or pid <= 0:
        return
    with contextlib.suppress(ProcessLookupError, OSError):
        os.kill(pid, signal.SIGKILL)


def _write_tree_script(
    tmp_path: Path,
    name: str,
    meta_file: Path,
    *,
    stdout_bytes: bytes,
    stderr_bytes: bytes,
    leader_ignores_sigterm: bool = False,
    grandchild_ignores_sigterm: bool = False,
    grandchild_new_session: bool = False,
    grandchild_sleep: float = 30.0,
) -> Path:
    """Create a real subprocess script that spawns a sleeping grandchild and emits partial output."""
    gc_ready_file = tmp_path / f"{name}.gc.json"
    grandchild_code = (
        "import json, os, pathlib, signal, sys, time\n"
        f"if {grandchild_ignores_sigterm!r}:\n"
        "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "target = pathlib.Path(sys.argv[1])\n"
        "tmp = target.with_suffix('.tmp')\n"
        "tmp.write_text(json.dumps({'pid': os.getpid(), 'pgid': os.getpgrp()}), encoding='utf-8')\n"
        "tmp.replace(target)\n"
        f"time.sleep({grandchild_sleep!r})\n"
    )
    script = tmp_path / f"{name}.py"
    script.write_text(
        "import json, os, pathlib, signal, subprocess, sys, time\n"
        f"if {leader_ignores_sigterm!r}:\n"
        "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        f"gc_ready = pathlib.Path({str(gc_ready_file)!r})\n"
        f"meta_file = pathlib.Path({str(meta_file)!r})\n"
        "gc = subprocess.Popen(\n"
        f"    [sys.executable, '-c', {grandchild_code!r}, str(gc_ready)],\n"
        f"    start_new_session={grandchild_new_session!r},\n"
        ")\n"
        "deadline = time.monotonic() + 3.0\n"
        "while not gc_ready.exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.01)\n"
        "gc_info = json.loads(gc_ready.read_text(encoding='utf-8'))\n"
        f"sys.stdout.buffer.write({stdout_bytes!r})\n"
        "sys.stdout.buffer.flush()\n"
        f"sys.stderr.buffer.write({stderr_bytes!r})\n"
        "sys.stderr.buffer.flush()\n"
        "tmp = meta_file.with_suffix('.tmp')\n"
        "tmp.write_text(\n"
        "    json.dumps({\n"
        "        'child_pid': os.getpid(),\n"
        "        'child_pgid': os.getpgrp(),\n"
        "        'gc_pid': gc_info['pid'],\n"
        "        'gc_pgid': gc_info['pgid'],\n"
        "    }),\n"
        "    encoding='utf-8',\n"
        ")\n"
        "tmp.replace(meta_file)\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    return script


@pytest.mark.skipif(os.name != "posix", reason="POSIX process-group isolation tests")
class TestRealPosixProcessTreeTimeout:
    @pytest.mark.parametrize(
        ("mode", "kwargs", "stdout_bytes", "stderr_bytes", "expected_stdout", "expected_stderr", "expected_partial"),
        [
            (
                "text",
                {},
                b"partial-out\r\n",
                b"partial-err\r\n",
                "partial-out\n",
                "partial-err\n",
                "partial-out\npartial-err",
            ),
            (
                "preserve_newlines",
                {"preserve_newlines": True},
                b"partial-out\r\n",
                b"partial-err\r\n",
                b"partial-out\r\n",
                b"partial-err\r\n",
                "partial-out\npartial-err",
            ),
            (
                "preserve_stdout_bytes",
                {"preserve_stdout_bytes": True},
                b"raw-\xff\r\n",
                b"err-\xff\r\n",
                b"raw-\xff\r\n",
                b"err-\xff\r\n",
                "raw-\ufffd\nerr-\ufffd",
            ),
        ],
    )
    def test_timeout_isolates_pgid_reaps_grandchild_and_preserves_partial_output(
        self,
        tmp_path: Path,
        mode: str,
        kwargs: dict[str, Any],
        stdout_bytes: bytes,
        stderr_bytes: bytes,
        expected_stdout: str | bytes,
        expected_stderr: str | bytes,
        expected_partial: str,
    ) -> None:
        meta_file = tmp_path / f"meta_{mode}.json"
        script = _write_tree_script(
            tmp_path,
            f"tree_{mode}",
            meta_file,
            stdout_bytes=stdout_bytes,
            stderr_bytes=stderr_bytes,
        )
        caller_pgid = os.getpgrp()
        gc_pid: int | None = None
        child_pid: int | None = None

        t0 = time.monotonic()
        try:
            with pytest.raises(subprocess.TimeoutExpired) as exc_info:
                run_command([sys.executable, str(script)], timeout=0.35, **kwargs)
            elapsed = time.monotonic() - t0

            meta = _wait_for_json(meta_file, timeout=1.0)
            child_pid = int(meta["child_pid"])
            child_pgid = int(meta["child_pgid"])
            gc_pid = int(meta["gc_pid"])
            gc_pgid = int(meta["gc_pgid"])

            assert elapsed < 3.0, f"timeout cleanup hung for {elapsed:.2f}s"
            assert child_pgid == child_pid
            assert child_pgid != caller_pgid
            assert gc_pgid == child_pgid
            assert _wait_pid_dead(gc_pid, timeout=1.0), f"grandchild {gc_pid} survived timeout in mode={mode}"

            exc = exc_info.value
            assert exc.timeout == pytest.approx(0.35)
            assert exc.stdout == expected_stdout
            assert exc.output == expected_stdout
            assert exc.stderr == expected_stderr
            assert _partial_output(exc) == expected_partial
        finally:
            _force_kill_pid(gc_pid)
            _force_kill_pid(child_pid)

    @pytest.mark.parametrize("leader_ignores_sigterm", [False, True])
    def test_timeout_escalates_sigkill_to_sigterm_ignoring_grandchild(
        self,
        tmp_path: Path,
        leader_ignores_sigterm: bool,
    ) -> None:
        meta_file = tmp_path / f"meta_sigign_{leader_ignores_sigterm}.json"
        script = _write_tree_script(
            tmp_path,
            f"sigign_{leader_ignores_sigterm}",
            meta_file,
            stdout_bytes=b"stubborn-out\n",
            stderr_bytes=b"stubborn-err\n",
            leader_ignores_sigterm=leader_ignores_sigterm,
            grandchild_ignores_sigterm=True,
        )
        caller_pgid = os.getpgrp()
        gc_pid: int | None = None
        child_pid: int | None = None

        t0 = time.monotonic()
        try:
            with pytest.raises(subprocess.TimeoutExpired) as exc_info:
                run_command([sys.executable, str(script)], timeout=0.35)
            elapsed = time.monotonic() - t0

            meta = _wait_for_json(meta_file, timeout=1.0)
            child_pid = int(meta["child_pid"])
            child_pgid = int(meta["child_pgid"])
            gc_pid = int(meta["gc_pid"])
            gc_pgid = int(meta["gc_pgid"])

            assert elapsed < 3.0, f"SIGKILL escalation took too long ({elapsed:.2f}s)"
            assert child_pgid == child_pid
            assert child_pgid != caller_pgid
            assert gc_pgid == child_pgid
            assert _wait_pid_dead(gc_pid, timeout=1.0), (
                f"SIGTERM-ignoring grandchild {gc_pid} survived timeout (leader_ignores_sigterm={leader_ignores_sigterm})"
            )
            assert _partial_output(exc_info.value) == "stubborn-out\nstubborn-err"
        finally:
            _force_kill_pid(gc_pid)
            _force_kill_pid(child_pid)

    def test_timeout_bounded_drain_does_not_hang_on_escaped_pipe_holder(self, tmp_path: Path) -> None:
        meta_file = tmp_path / "meta_escaped.json"
        script = _write_tree_script(
            tmp_path,
            "escaped_pipe",
            meta_file,
            stdout_bytes=b"before-escape\n",
            stderr_bytes=b"",
            grandchild_new_session=True,
            grandchild_sleep=4.0,
        )
        caller_pgid = os.getpgrp()
        gc_pid: int | None = None
        child_pid: int | None = None

        t0 = time.monotonic()
        try:
            with pytest.raises(subprocess.TimeoutExpired) as exc_info:
                run_command([sys.executable, str(script)], timeout=0.35)
            elapsed = time.monotonic() - t0

            meta = _wait_for_json(meta_file, timeout=1.0)
            child_pid = int(meta["child_pid"])
            child_pgid = int(meta["child_pgid"])
            gc_pid = int(meta["gc_pid"])

            assert elapsed < 2.2, f"bounded drain hung on escaped pipe-holder ({elapsed:.2f}s)"
            assert child_pgid == child_pid
            assert child_pgid != caller_pgid
            assert _wait_pid_dead(child_pid, timeout=1.0)
            assert _partial_output(exc_info.value) == "before-escape"
        finally:
            _force_kill_pid(gc_pid)
            _force_kill_pid(child_pid)

    @pytest.mark.parametrize("abort_exc", [KeyboardInterrupt("ctrl-c"), SystemExit(130)])
    def test_base_exception_abort_kills_process_group_and_reaps_leader(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        abort_exc: BaseException,
    ) -> None:
        meta_file = tmp_path / f"meta_abort_{type(abort_exc).__name__}.json"
        script = _write_tree_script(
            tmp_path,
            f"abort_{type(abort_exc).__name__}",
            meta_file,
            stdout_bytes=b"running\n",
            stderr_bytes=b"",
            grandchild_ignores_sigterm=True,
        )
        real_popen = subprocess.Popen
        spawned: list[subprocess.Popen[Any]] = []

        class _AbortingPopen(real_popen):  # type: ignore[misc]
            def communicate(self, *args: Any, **kwargs: Any) -> tuple[Any, Any]:
                _wait_for_json(meta_file, timeout=3.0)
                raise abort_exc

        def _fake_popen(*args: Any, **kwargs: Any) -> subprocess.Popen[Any]:
            proc = _AbortingPopen(*args, **kwargs)
            spawned.append(proc)
            return proc

        monkeypatch.setattr(commands.subprocess, "Popen", _fake_popen)
        gc_pid: int | None = None
        child_pid: int | None = None

        try:
            with pytest.raises(type(abort_exc)):
                run_command([sys.executable, str(script)], timeout=10.0)

            assert len(spawned) == 1
            proc = spawned[0]
            meta = _wait_for_json(meta_file, timeout=1.0)
            child_pid = int(meta["child_pid"])
            gc_pid = int(meta["gc_pid"])

            assert int(meta["child_pgid"]) == child_pid
            assert int(meta["child_pgid"]) != os.getpgrp()
            assert _wait_pid_dead(gc_pid, timeout=1.0), f"grandchild {gc_pid} survived {type(abort_exc).__name__}"
            assert proc.returncode is not None, f"leader left unreaped after {type(abort_exc).__name__}"
            with pytest.raises(ChildProcessError):
                os.waitpid(proc.pid, os.WNOHANG)
            assert proc.stdout is not None and proc.stdout.closed
            assert proc.stderr is not None and proc.stderr.closed
        finally:
            _force_kill_pid(gc_pid)
            _force_kill_pid(child_pid)
            for proc in spawned:
                with contextlib.suppress(ProcessLookupError, OSError):
                    os.killpg(proc.pid, signal.SIGKILL)
                with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                    proc.wait(timeout=1.0)


class TestCallerPgidSafetyAndNonPosixFallback:
    @pytest.mark.parametrize("unsafe_pgid", ["caller", 0, -1, -99, None])
    def test_terminate_process_tree_never_calls_killpg_for_caller_or_nonpositive_pgid(
        self,
        monkeypatch: pytest.MonkeyPatch,
        unsafe_pgid: str | int | None,
    ) -> None:
        caller_pgid = 42424
        monkeypatch.setattr(commands.os, "name", "posix")
        monkeypatch.setattr(commands.os, "getpgrp", lambda: caller_pgid, raising=False)
        killpg = MagicMock()
        monkeypatch.setattr(commands.os, "killpg", killpg, raising=False)

        events: list[str] = []
        state = {"alive": True}
        stdout_pipe = MagicMock()
        stderr_pipe = MagicMock()

        def _wait(timeout: float | None = None) -> int:
            events.append(f"wait:{timeout}")
            if len(events) == 2:
                raise subprocess.TimeoutExpired(cmd=["cmd"], timeout=timeout or 0.0)
            state["alive"] = False
            return -9

        proc = SimpleNamespace(
            pid=99999,
            returncode=None,
            stdin=None,
            stdout=stdout_pipe,
            stderr=stderr_pipe,
            poll=lambda: None if state["alive"] else -9,
            terminate=lambda: events.append("terminate"),
            kill=lambda: events.append("kill"),
            wait=_wait,
        )

        pgid_arg = caller_pgid if unsafe_pgid == "caller" else unsafe_pgid
        commands._terminate_process_tree(proc, pgid_arg, grace_seconds=0.01)  # type: ignore[arg-type]

        killpg.assert_not_called()
        assert events[0] == "terminate"
        assert "kill" in events
        assert state["alive"] is False
        stdout_pipe.close.assert_called_once_with()
        stderr_pipe.close.assert_called_once_with()

    @pytest.mark.parametrize("reported_pgid", ["caller", 0, -7, 88888])
    def test_run_command_never_calls_killpg_when_captured_pgid_is_unsafe_or_unisolated(
        self,
        monkeypatch: pytest.MonkeyPatch,
        reported_pgid: str | int,
    ) -> None:
        caller_pgid = 51515
        child_pid = 77777
        monkeypatch.setattr(commands.os, "name", "posix")
        monkeypatch.setattr(commands.os, "getpgrp", lambda: caller_pgid, raising=False)
        resolved = caller_pgid if reported_pgid == "caller" else reported_pgid
        monkeypatch.setattr(commands.os, "getpgid", lambda pid: resolved, raising=False)
        killpg = MagicMock()
        monkeypatch.setattr(commands.os, "killpg", killpg, raising=False)

        events: list[str] = []
        state = {"alive": True, "comm_calls": 0}

        def _communicate(timeout: float | None = None) -> tuple[str, str]:
            state["comm_calls"] += 1
            if state["comm_calls"] == 1:
                raise subprocess.TimeoutExpired(cmd=["fake"], timeout=0.5, output=b"partial\n", stderr=b"err\n")
            state["alive"] = False
            return ("partial\n", "err\n")

        def _wait(timeout: float | None = None) -> int:
            events.append("wait")
            if events.count("wait") == 1:
                raise subprocess.TimeoutExpired(cmd=["fake"], timeout=timeout or 0.0)
            state["alive"] = False
            return -9

        proc = SimpleNamespace(
            pid=child_pid,
            returncode=None,
            stdin=None,
            stdout=MagicMock(),
            stderr=MagicMock(),
            poll=lambda: None if state["alive"] else -9,
            terminate=lambda: events.append("terminate"),
            kill=lambda: events.append("kill"),
            wait=_wait,
            communicate=_communicate,
        )
        monkeypatch.setattr(commands.subprocess, "Popen", lambda *a, **kw: proc)

        with pytest.raises(subprocess.TimeoutExpired) as exc_info:
            run_command(["fake"], timeout=0.5)

        killpg.assert_not_called()
        assert events[:3] == ["terminate", "wait", "kill"]
        assert exc_info.value.stdout == "partial\n"
        assert exc_info.value.stderr == "err\n"

    def test_non_posix_fallback_omits_start_new_session_and_uses_proc_terminate_and_kill(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(commands.os, "name", "nt")
        killpg = MagicMock()
        monkeypatch.setattr(commands.os, "killpg", killpg, raising=False)

        captured_kwargs: dict[str, Any] = {}
        events: list[str] = []
        state = {"alive": True, "comm_calls": 0}

        def _communicate(timeout: float | None = None) -> tuple[str, str]:
            state["comm_calls"] += 1
            if state["comm_calls"] == 1:
                raise subprocess.TimeoutExpired(cmd=["win-tool"], timeout=0.4)
            state["alive"] = False
            return ("win-out\n", "win-err\n")

        def _wait(timeout: float | None = None) -> int:
            events.append("wait")
            if events.count("wait") == 1:
                raise subprocess.TimeoutExpired(cmd=["win-tool"], timeout=timeout or 0.0)
            state["alive"] = False
            return 1

        proc = SimpleNamespace(
            pid=31337,
            returncode=None,
            stdin=None,
            stdout=MagicMock(),
            stderr=MagicMock(),
            poll=lambda: None if state["alive"] else 1,
            terminate=lambda: events.append("terminate"),
            kill=lambda: events.append("kill"),
            wait=_wait,
            communicate=_communicate,
        )

        def _fake_popen(cmd: list[str], **kwargs: Any) -> Any:
            captured_kwargs.update(kwargs)
            return proc

        monkeypatch.setattr(commands.subprocess, "Popen", _fake_popen)

        with pytest.raises(subprocess.TimeoutExpired) as exc_info:
            run_command(["win-tool"], timeout=0.4)

        assert "start_new_session" not in captured_kwargs
        killpg.assert_not_called()
        assert events[:3] == ["terminate", "wait", "kill"]
        assert exc_info.value.stdout == "win-out\n"
        assert exc_info.value.stderr == "win-err\n"


class TestLegacySubprocessRunCompatAndCheckErrors:
    def test_monkeypatched_subprocess_run_is_honored_without_calling_popen(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        seen: list[tuple[list[str], dict[str, Any]]] = []

        def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
            seen.append((list(cmd), dict(kwargs)))
            if cmd == ["fail"]:
                return subprocess.CompletedProcess(cmd, 7, stdout="out", stderr="boom\n")
            if kwargs.get("text"):
                return subprocess.CompletedProcess(cmd, 0, stdout="hello\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout=b"raw\r\n", stderr=b"")

        popen_spy = MagicMock(side_effect=AssertionError("Popen must not run when subprocess.run is patched"))
        monkeypatch.setattr(commands.subprocess, "run", _fake_run)
        monkeypatch.setattr(commands.subprocess, "Popen", popen_spy)

        ok_text = run_command(["echo", "hi"], timeout=2)
        assert ok_text.stdout == "hello\n"
        assert "env" not in seen[0][1]

        ok_raw = run_command(["git", "diff"], preserve_newlines=True)
        assert ok_raw.stdout == "raw\r\n"

        with pytest.raises(CommandExecutionError) as exc_info:
            run_command(["fail"], check=True)
        assert exc_info.value.returncode == 7
        assert "boom" in str(exc_info.value)
        popen_spy.assert_not_called()
