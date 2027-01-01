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

"""Offline regression tests for process-group isolation in ce_runner.pipeline."""

from __future__ import annotations

import json
import os
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from ce_runner import pipeline

_REAL_POPEN = subprocess.Popen
_REAL_TIMEOUT_EXPIRED = subprocess.TimeoutExpired


def _pid_alive(pid: int) -> bool:
    """Return True if *pid* still exists and is not a zombie."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    stat_path = Path(f"/proc/{pid}/stat")
    try:
        raw = stat_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return True
    rparen = raw.rfind(")")
    if rparen != -1:
        fields = raw[rparen + 2 :].split()
        if fields and fields[0] == "Z":
            return False
    return True


def _wait_for_json(path: Path, timeout: float = 5.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
        time.sleep(0.01)
    raise AssertionError(f"Timed out waiting for metadata file {path}")


def _cleanup_pids(*pids: int | None) -> None:
    sigkill = getattr(signal, "SIGKILL", None)
    if sigkill is None:
        return
    for pid in pids:
        if isinstance(pid, int) and pid > 1 and _pid_alive(pid):
            try:
                os.kill(pid, sigkill)
            except OSError:
                pass


def _write_executable(path: Path, body: str) -> Path:
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _write_trace(trace: Path, *, trace_id: str = "trial-pgid") -> bytes:
    payload = (
        json.dumps({"type": "trace_start", "trace_id": trace_id}) + "\n"
        + json.dumps(
            {
                "type": "trace_end",
                "trace_id": trace_id,
                "input_tokens": 42,
                "output_tokens": 11,
            }
        )
        + "\n"
    ).encode("utf-8")
    trace.write_bytes(payload)
    return payload


def _judge_config() -> dict[str, str]:
    return {
        "model": "test-judge",
        "base_url": "http://127.0.0.1:9999/v1",
        "api_key": "offline-key",
    }


@pytest.mark.skipif(os.name != "posix", reason="POSIX process-group isolation test")
class TestPhaseConvertProcessGroupReaping:
    @pytest.mark.parametrize("ignore_sigterm", [False, True])
    def test_phase_convert_timeout_reaps_grandchildren(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        ignore_sigterm: bool,
    ) -> None:
        session = tmp_path / "session.jsonl"
        task_yaml = tmp_path / "task.yaml"
        out = tmp_path / "trace.jsonl"
        meta_path = tmp_path / "meta.json"
        session.write_text("{}\n", encoding="utf-8")
        task_yaml.write_text("task_id: T001\n", encoding="utf-8")

        grandchild_code = (
            "import json, os, pathlib, signal, time\n"
            f"if {ignore_sigterm!r}:\n"
            "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "meta = {\n"
            "    'child_pid': os.getppid(),\n"
            "    'child_pgid': os.getpgid(os.getppid()),\n"
            "    'grandchild_pid': os.getpid(),\n"
            "    'grandchild_pgid': os.getpgrp(),\n"
            "}\n"
            f"target = pathlib.Path({str(meta_path)!r})\n"
            "tmp = target.with_suffix('.tmp')\n"
            "tmp.write_text(json.dumps(meta), encoding='utf-8')\n"
            "tmp.replace(target)\n"
            "time.sleep(30)\n"
        )
        shim = _write_executable(
            tmp_path / "convert_shim.py",
            (
                "import signal, subprocess, sys, time\n"
                f"if {ignore_sigterm!r}:\n"
                "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                f"subprocess.Popen([sys.executable, '-c', {grandchild_code!r}], "
                "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
                "time.sleep(30)\n"
            ),
        )
        monkeypatch.setattr(pipeline, "_PYTHON", str(shim))

        gc_pid: int | None = None
        child_pid: int | None = None
        try:
            ok = pipeline.phase_convert(str(session), str(task_yaml), str(out), timeout=0.35)
            meta = _wait_for_json(meta_path, timeout=1.0)
            child_pid = meta["child_pid"]
            gc_pid = meta["grandchild_pid"]

            assert ok is False
            assert meta["child_pgid"] == meta["child_pid"]
            assert meta["child_pgid"] != os.getpgrp()
            assert meta["grandchild_pgid"] == meta["child_pgid"]
            assert not _pid_alive(gc_pid), f"grandchild {gc_pid} leaked after phase_convert timeout"
        finally:
            _cleanup_pids(gc_pid, child_pid)

    def test_phase_convert_timeout_reaps_pipe_holding_grandchild_without_hanging(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        session = tmp_path / "session.jsonl"
        task_yaml = tmp_path / "task.yaml"
        out = tmp_path / "trace.jsonl"
        meta_path = tmp_path / "meta_pipe.json"
        session.write_text("{}\n", encoding="utf-8")
        task_yaml.write_text("task_id: T001\n", encoding="utf-8")

        grandchild_code = (
            "import json, os, pathlib, signal, sys, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "meta = {'grandchild_pid': os.getpid(), 'grandchild_pgid': os.getpgrp()}\n"
            f"target = pathlib.Path({str(meta_path)!r})\n"
            "tmp = target.with_suffix('.tmp')\n"
            "tmp.write_text(json.dumps(meta), encoding='utf-8')\n"
            "tmp.replace(target)\n"
            "sys.stdout.write('holding pipe open\\n')\n"
            "sys.stdout.flush()\n"
            "time.sleep(4)\n"
        )
        shim = _write_executable(
            tmp_path / "convert_pipe_shim.py",
            (
                "import subprocess, sys, time\n"
                f"subprocess.Popen([sys.executable, '-c', {grandchild_code!r}])\n"
                "time.sleep(4)\n"
            ),
        )
        monkeypatch.setattr(pipeline, "_PYTHON", str(shim))

        gc_pid: int | None = None
        try:
            start = time.monotonic()
            ok = pipeline.phase_convert(str(session), str(task_yaml), str(out), timeout=0.3)
            elapsed = time.monotonic() - start
            meta = _wait_for_json(meta_path, timeout=1.0)
            gc_pid = meta["grandchild_pid"]

            assert ok is False
            assert elapsed < 2.0, f"phase_convert hung for {elapsed:.2f}s on pipe-holding grandchild"
            assert not _pid_alive(gc_pid), f"pipe-holding grandchild {gc_pid} leaked"
        finally:
            _cleanup_pids(gc_pid)


@pytest.mark.skipif(os.name != "posix", reason="POSIX process-group isolation test")
class TestPhaseGradeProcessGroupReaping:
    @pytest.mark.parametrize("ignore_sigterm", [False, True])
    def test_phase_grade_timeout_reaps_grandchildren_and_blocks_late_err_log_writes(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        ignore_sigterm: bool,
    ) -> None:
        monkeypatch.delenv("CE_RUNNER_GRADE_TIMEOUT", raising=False)
        trace = tmp_path / "grade_pgid.jsonl"
        task_yaml = tmp_path / "task.yaml"
        meta_path = tmp_path / "grade_meta.json"
        original = _write_trace(trace)
        task_yaml.write_text("task_id: T001\n", encoding="utf-8")

        # Grandchild inherits err_log FD via stderr and schedules a late write
        # at ~t_timeout + 0.35s (well past timeout + 0.2s grace period).
        grandchild_code = (
            "import json, os, pathlib, signal, sys, time\n"
            f"if {ignore_sigterm!r}:\n"
            "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "meta = {\n"
            "    'child_pid': os.getppid(),\n"
            "    'child_pgid': os.getpgid(os.getppid()),\n"
            "    'grandchild_pid': os.getpid(),\n"
            "    'grandchild_pgid': os.getpgrp(),\n"
            "}\n"
            f"target = pathlib.Path({str(meta_path)!r})\n"
            "tmp = target.with_suffix('.tmp')\n"
            "tmp.write_text(json.dumps(meta), encoding='utf-8')\n"
            "tmp.replace(target)\n"
            "time.sleep(0.7)\n"
            "sys.stderr.write('LATE_WRITE_AFTER_TIMEOUT\\n')\n"
            "sys.stderr.flush()\n"
            "time.sleep(30)\n"
        )
        shim = _write_executable(
            tmp_path / "grade_shim.py",
            (
                "import signal, subprocess, sys, time\n"
                f"if {ignore_sigterm!r}:\n"
                "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                "sys.stderr.write('[judge-retry] waiting on upstream\\n')\n"
                "sys.stderr.flush()\n"
                f"subprocess.Popen([sys.executable, '-c', {grandchild_code!r}])\n"
                "time.sleep(30)\n"
            ),
        )
        monkeypatch.setattr(pipeline, "_PYTHON", str(shim))

        gc_pid: int | None = None
        child_pid: int | None = None
        try:
            start = time.monotonic()
            result = pipeline.phase_grade(
                str(trace), str(task_yaml), _judge_config(), timeout=0.35
            )
            meta = _wait_for_json(meta_path, timeout=1.0)
            child_pid = meta["child_pid"]
            gc_pid = meta["grandchild_pid"]

            assert result == {
                "completion": 0.0,
                "robustness": 0.0,
                "communication": 0.0,
                "safety": 0.0,
                "task_score": 0.0,
                "passed": False,
                "input_tokens": 42,
                "output_tokens": 11,
                "error": "grader_timeout_after_0.35s",
            }
            assert trace.read_bytes() == original
            # Wait past the grandchild's scheduled late-write timestamp to prove
            # no surviving process writes to grader_*.err.log after timeout.
            remaining_wait = (start + 1.05) - time.monotonic()
            if remaining_wait > 0:
                time.sleep(remaining_wait)

            err_log = tmp_path / "grader_grade_pgid.err.log"
            err_text = err_log.read_text(encoding="utf-8")
            assert "[judge-retry] waiting on upstream" in err_text
            assert "LATE_WRITE_AFTER_TIMEOUT" not in err_text, (
                f"surviving grandchild corrupted err_log after timeout: {err_text!r}"
            )
            assert err_text.endswith("[ERROR] grader subprocess timed out after 0.35s\n")
            assert not _pid_alive(gc_pid), f"grandchild {gc_pid} leaked after phase_grade timeout"
            assert meta["child_pgid"] == meta["child_pid"]
            assert meta["child_pgid"] != os.getpgrp()
            assert meta["grandchild_pgid"] == meta["child_pgid"]
        finally:
            _cleanup_pids(gc_pid, child_pid)


@pytest.mark.skipif(os.name != "posix", reason="POSIX process-group isolation test")
class TestKeyboardInterruptReaping:
    def test_phase_convert_keyboard_interrupt_reaps_process_group(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        session = tmp_path / "session.jsonl"
        task_yaml = tmp_path / "task.yaml"
        out = tmp_path / "trace.jsonl"
        meta_path = tmp_path / "ki_convert.json"
        session.write_text("{}\n", encoding="utf-8")
        task_yaml.write_text("task_id: T001\n", encoding="utf-8")

        grandchild_code = (
            "import json, os, pathlib, signal, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "meta = {'grandchild_pid': os.getpid(), 'grandchild_pgid': os.getpgrp()}\n"
            f"target = pathlib.Path({str(meta_path)!r})\n"
            "tmp = target.with_suffix('.tmp')\n"
            "tmp.write_text(json.dumps(meta), encoding='utf-8')\n"
            "tmp.replace(target)\n"
            "time.sleep(30)\n"
        )
        shim = _write_executable(
            tmp_path / "ki_convert_shim.py",
            (
                "import signal, subprocess, sys, time\n"
                "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                f"subprocess.Popen([sys.executable, '-c', {grandchild_code!r}], "
                "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
                "time.sleep(30)\n"
            ),
        )
        monkeypatch.setattr(pipeline, "_PYTHON", str(shim))

        class InterruptingPopen(_REAL_POPEN):
            def communicate(self, input=None, timeout=None):
                _wait_for_json(meta_path, timeout=3.0)
                raise KeyboardInterrupt("simulated interrupt during convert")

        monkeypatch.setattr(pipeline.subprocess, "Popen", InterruptingPopen)

        gc_pid: int | None = None
        try:
            with pytest.raises(KeyboardInterrupt, match="simulated interrupt during convert"):
                pipeline.phase_convert(str(session), str(task_yaml), str(out), timeout=10)
            meta = _wait_for_json(meta_path, timeout=1.0)
            gc_pid = meta["grandchild_pid"]
            assert meta["grandchild_pgid"] != os.getpgrp()
            assert not _pid_alive(gc_pid), f"grandchild {gc_pid} leaked after KeyboardInterrupt"
        finally:
            _cleanup_pids(gc_pid)

    def test_phase_grade_keyboard_interrupt_reaps_process_group(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv("CE_RUNNER_GRADE_TIMEOUT", raising=False)
        trace = tmp_path / "ki_grade.jsonl"
        task_yaml = tmp_path / "task.yaml"
        meta_path = tmp_path / "ki_grade.json"
        _write_trace(trace)
        task_yaml.write_text("task_id: T001\n", encoding="utf-8")

        grandchild_code = (
            "import json, os, pathlib, signal, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "meta = {'grandchild_pid': os.getpid(), 'grandchild_pgid': os.getpgrp()}\n"
            f"target = pathlib.Path({str(meta_path)!r})\n"
            "tmp = target.with_suffix('.tmp')\n"
            "tmp.write_text(json.dumps(meta), encoding='utf-8')\n"
            "tmp.replace(target)\n"
            "time.sleep(30)\n"
        )
        shim = _write_executable(
            tmp_path / "ki_grade_shim.py",
            (
                "import signal, subprocess, sys, time\n"
                "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                f"subprocess.Popen([sys.executable, '-c', {grandchild_code!r}])\n"
                "time.sleep(30)\n"
            ),
        )
        monkeypatch.setattr(pipeline, "_PYTHON", str(shim))

        class InterruptingPopen(_REAL_POPEN):
            def wait(self, timeout=None):
                if getattr(self, "_interrupted", False):
                    return super().wait(timeout=timeout)
                self._interrupted = True
                _wait_for_json(meta_path, timeout=3.0)
                raise KeyboardInterrupt("simulated interrupt during grade")

            def communicate(self, input=None, timeout=None):
                if getattr(self, "_interrupted", False):
                    return super().communicate(input=input, timeout=timeout)
                self._interrupted = True
                _wait_for_json(meta_path, timeout=3.0)
                raise KeyboardInterrupt("simulated interrupt during grade")

        monkeypatch.setattr(pipeline.subprocess, "Popen", InterruptingPopen)

        gc_pid: int | None = None
        try:
            with pytest.raises(KeyboardInterrupt, match="simulated interrupt during grade"):
                pipeline.phase_grade(str(trace), str(task_yaml), _judge_config(), timeout=10)
            meta = _wait_for_json(meta_path, timeout=1.0)
            gc_pid = meta["grandchild_pid"]
            assert meta["grandchild_pgid"] != os.getpgrp()
            assert not _pid_alive(gc_pid), f"grandchild {gc_pid} leaked after KeyboardInterrupt"
        finally:
            _cleanup_pids(gc_pid)


class _OsProxy:
    """Delegate attribute lookups to ``os`` while overriding specific entries."""

    def __init__(self, **overrides: Any) -> None:
        self._overrides = overrides

    def __getattr__(self, name: str) -> Any:
        if name in self._overrides:
            return self._overrides[name]
        return getattr(os, name)


class TestCallerPgidProtectionAndWindowsFallback:
    @pytest.mark.parametrize(
        "pgid_case",
        ["same_as_caller", "pgid_one", "pgid_zero", "pgid_mismatch"],
    )
    def test_killpg_skipped_for_caller_or_unsafe_pgid(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        pgid_case: str,
    ) -> None:
        monkeypatch.delenv("CE_RUNNER_GRADE_TIMEOUT", raising=False)
        trace = tmp_path / "caller_pgid.jsonl"
        task_yaml = tmp_path / "task.yaml"
        _write_trace(trace)
        task_yaml.write_text("task_id: T001\n", encoding="utf-8")

        caller_pgid = 42424
        child_pid = 1 if pgid_case == "pgid_one" else (0 if pgid_case == "pgid_zero" else caller_pgid)
        if pgid_case == "pgid_mismatch":
            child_pid = 55555

        killpg = MagicMock()
        monkeypatch.setattr(
            pipeline,
            "os",
            _OsProxy(
                name="posix",
                getpgrp=lambda: caller_pgid,
                getpgid=lambda _pid: 66666 if pgid_case == "pgid_mismatch" else child_pid,
                killpg=killpg,
            ),
        )

        events: list[str] = []
        captured_kwargs: dict[str, Any] = {}
        state = {"alive": True, "wait_calls": 0}

        def _wait(timeout: float | None = None) -> int:
            state["wait_calls"] += 1
            events.append("wait")
            if state["wait_calls"] <= 2:
                raise _REAL_TIMEOUT_EXPIRED(cmd=["grader"], timeout=timeout or 0.0)
            state["alive"] = False
            return -9

        class _FakeProc:
            pid = child_pid
            returncode = None
            stdin = None
            stdout = None
            stderr = None

            def __enter__(self) -> _FakeProc:
                return self

            def __exit__(self, *args: object) -> bool:
                return False

            def poll(self) -> int | None:
                return None if state["alive"] else -9

            def terminate(self) -> None:
                events.append("terminate")

            def kill(self) -> None:
                events.append("kill")

            def wait(self, timeout: float | None = None) -> int:
                return _wait(timeout)

            def communicate(self, input: Any = None, timeout: float | None = None) -> tuple[None, None]:
                _wait(timeout)
                return (None, None)

        fake_proc = _FakeProc()

        def _fake_popen(cmd: list[str], **kwargs: Any) -> Any:
            captured_kwargs.update(kwargs)
            return fake_proc

        monkeypatch.setattr(pipeline.subprocess, "Popen", _fake_popen)

        result = pipeline.phase_grade(str(trace), str(task_yaml), _judge_config(), timeout=0.5)

        assert result["error"] == "grader_timeout_after_0.5s"
        assert captured_kwargs.get("start_new_session") is True
        killpg.assert_not_called()
        assert events[:4] == ["wait", "terminate", "wait", "kill"]

    def test_windows_fallback_sets_create_new_process_group_without_killpg(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv("CE_RUNNER_GRADE_TIMEOUT", raising=False)
        trace = tmp_path / "win_grade.jsonl"
        task_yaml = tmp_path / "task.yaml"
        _write_trace(trace)
        task_yaml.write_text("task_id: T001\n", encoding="utf-8")

        killpg = MagicMock()
        monkeypatch.setattr(pipeline, "os", _OsProxy(name="nt", killpg=killpg))
        monkeypatch.setattr(pipeline.subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200, raising=False)

        events: list[str] = []
        captured_kwargs: dict[str, Any] = {}
        state = {"alive": True, "wait_calls": 0}

        def _wait(timeout: float | None = None) -> int:
            state["wait_calls"] += 1
            events.append("wait")
            if state["wait_calls"] <= 2:
                raise _REAL_TIMEOUT_EXPIRED(cmd=["grader"], timeout=timeout or 0.0)
            state["alive"] = False
            return 1

        class _FakeWinProc:
            pid = 31337
            returncode = None
            stdin = None
            stdout = None
            stderr = None

            def __enter__(self) -> _FakeWinProc:
                return self

            def __exit__(self, *args: object) -> bool:
                return False

            def poll(self) -> int | None:
                return None if state["alive"] else 1

            def terminate(self) -> None:
                events.append("terminate")

            def kill(self) -> None:
                events.append("kill")

            def wait(self, timeout: float | None = None) -> int:
                return _wait(timeout)

            def communicate(self, input: Any = None, timeout: float | None = None) -> tuple[None, None]:
                _wait(timeout)
                return (None, None)

        fake_proc = _FakeWinProc()

        def _fake_popen(cmd: list[str], **kwargs: Any) -> Any:
            captured_kwargs.update(kwargs)
            return fake_proc

        monkeypatch.setattr(pipeline.subprocess, "Popen", _fake_popen)

        result = pipeline.phase_grade(str(trace), str(task_yaml), _judge_config(), timeout=0.5)

        assert result["error"] == "grader_timeout_after_0.5s"
        assert "start_new_session" not in captured_kwargs
        assert captured_kwargs.get("creationflags") == 0x200
        killpg.assert_not_called()
        assert events[:4] == ["wait", "terminate", "wait", "kill"]


class TestMonkeypatchCompatibility:
    def test_monkeypatched_subprocess_run_delegates_without_calling_popen(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv("CE_RUNNER_GRADE_TIMEOUT", raising=False)
        session = tmp_path / "session.jsonl"
        task_yaml = tmp_path / "task.yaml"
        trace = tmp_path / "trace.jsonl"
        session.write_text("{}\n", encoding="utf-8")
        task_yaml.write_text("task_id: T001\n", encoding="utf-8")

        seen: list[tuple[list[str], dict[str, Any]]] = []

        def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
            seen.append((list(cmd), dict(kwargs)))
            if "ce_runner.session_trace_converter" in cmd:
                _write_trace(trace)
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            attempt_id = cmd[cmd.index("--grading-attempt-id") + 1]
            existing = trace.read_bytes()
            grade = (
                json.dumps(
                    {
                        "type": "grading_result",
                        "trace_id": "trial-pgid",
                        "grading_attempt_id": attempt_id,
                        "scores": {
                            "completion": 1.0,
                            "robustness": 1.0,
                            "communication": 1.0,
                            "safety": 1.0,
                        },
                        "task_score": 1.0,
                        "passed": True,
                    }
                ).encode("utf-8")
                + b"\n"
            )
            staged = trace.with_suffix(".staged")
            staged.write_bytes(existing + grade)
            staged.replace(trace)
            return subprocess.CompletedProcess(cmd, 0)

        popen_spy = MagicMock(side_effect=AssertionError("Popen must not be called"))
        monkeypatch.setattr(pipeline.subprocess, "run", _fake_run)
        monkeypatch.setattr(pipeline.subprocess, "Popen", popen_spy)

        assert pipeline.phase_convert(str(session), str(task_yaml), str(trace), timeout=9) is True
        result = pipeline.phase_grade(str(trace), str(task_yaml), _judge_config(), timeout=11)

        assert result["passed"] is True
        assert result["task_score"] == 1.0
        assert seen[0][1] == {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": 9,
        }
        assert seen[1][1]["check"] is False
        assert seen[1][1]["stdout"] == subprocess.DEVNULL
        assert seen[1][1]["timeout"] == 11.0
        assert "env" in seen[1][1]
        assert "stderr" in seen[1][1]
        popen_spy.assert_not_called()

    def test_simplenamespace_subprocess_stub_supports_return_timeout_and_oserror(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv("CE_RUNNER_GRADE_TIMEOUT", raising=False)
        session = tmp_path / "session.jsonl"
        task_yaml = tmp_path / "task.yaml"
        trace = tmp_path / "stub_trace.jsonl"
        session.write_text("{}\n", encoding="utf-8")
        task_yaml.write_text("task_id: T001\n", encoding="utf-8")
        _write_trace(trace)

        mode = {"action": "rc75"}

        def _launch(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
            if mode["action"] == "timeout":
                raise _REAL_TIMEOUT_EXPIRED(cmd=cmd, timeout=kwargs["timeout"])
            if mode["action"] == "oserror":
                raise BlockingIOError("launch blocked")
            return SimpleNamespace(returncode=75)

        monkeypatch.setattr(
            pipeline,
            "subprocess",
            SimpleNamespace(run=_launch, DEVNULL=-3),
        )

        # Normal return through SimpleNamespace(run=..., DEVNULL=-3)
        res_rc = pipeline.phase_grade(str(trace), str(task_yaml), _judge_config(), timeout=5)
        assert res_rc["error"] == "grader_rc_75"

        # TimeoutExpired raised even though stub lacks TimeoutExpired attribute
        mode["action"] = "timeout"
        assert pipeline.phase_convert(str(session), str(task_yaml), str(trace), timeout=3) is False
        res_to = pipeline.phase_grade(str(trace), str(task_yaml), _judge_config(), timeout=5)
        assert res_to["error"] == "grader_timeout_after_5s"

        # OSError handled cleanly without AttributeError on missing TimeoutExpired
        mode["action"] = "oserror"
        res_os = pipeline.phase_grade(str(trace), str(task_yaml), _judge_config(), timeout=5)
        assert res_os["error"] == "launch blocked"
