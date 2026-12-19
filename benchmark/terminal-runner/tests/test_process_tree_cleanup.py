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

"""Regression tests for POSIX process-group cleanup when a leader exits early."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.skipif(
    os.name != "posix", reason="requires POSIX process groups and fork"
)


def _wait_pid_dead(pid: int, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


def _cleanup_pid(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def test_total_timeout_kills_descendant_after_wrapper_exits(
    runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pid_file = tmp_path / "descendant.pid"
    monkeypatch.setattr(runner.OpenClawExternalAgent, "_OPENCLAW_TIMEOUT_SEC", 1)
    monkeypatch.setenv("OPENCLAW_TIMEOUT", "1")
    monkeypatch.setenv("OPENCLAW_NO_OUTPUT_TIMEOUT", "10")

    code = f"""
import os, time
if os.fork() == 0:
    with open({str(pid_file)!r}, "w", encoding="utf-8") as fh:
        fh.write(str(os.getpid()))
    time.sleep(30)
    os._exit(0)
os.write(1, b"wrapper done\\n")
time.sleep(0.05)
os._exit(0)
"""
    rc, stdout, _ = runner.OpenClawExternalAgent._sync_run_openclaw(
        [sys.executable, "-c", code]
    )
    assert rc == 0
    assert stdout == "wrapper done\n"
    assert pid_file.is_file()
    descendant_pid = int(pid_file.read_text(encoding="utf-8").strip())
    try:
        assert _wait_pid_dead(
            descendant_pid
        ), f"descendant pid {descendant_pid} leaked after total timeout"
    finally:
        _cleanup_pid(descendant_pid)


def test_no_output_timeout_kills_descendant_after_wrapper_exits(
    runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pid_file = tmp_path / "descendant.pid"
    monkeypatch.setattr(runner.OpenClawExternalAgent, "_OPENCLAW_TIMEOUT_SEC", 10)
    monkeypatch.setenv("OPENCLAW_TIMEOUT", "10")
    monkeypatch.setenv("OPENCLAW_NO_OUTPUT_TIMEOUT", "1")

    code = f"""
import os, time
if os.fork() == 0:
    with open({str(pid_file)!r}, "w", encoding="utf-8") as fh:
        fh.write(str(os.getpid()))
    time.sleep(30)
    os._exit(0)
time.sleep(0.05)
os._exit(0)
"""
    rc, stdout, stderr = runner.OpenClawExternalAgent._sync_run_openclaw(
        [sys.executable, "-c", code]
    )
    assert rc == 0
    assert stdout == ""
    assert "no stdout for 1s (likely API hang)" in stderr
    assert pid_file.is_file()
    descendant_pid = int(pid_file.read_text(encoding="utf-8").strip())
    try:
        assert _wait_pid_dead(
            descendant_pid
        ), f"descendant pid {descendant_pid} leaked after no-output timeout"
    finally:
        _cleanup_pid(descendant_pid)


def test_stdout_cap_kills_descendant_after_wrapper_exits(
    runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pid_file = tmp_path / "descendant.pid"
    monkeypatch.setattr(runner.OpenClawExternalAgent, "_OPENCLAW_TIMEOUT_SEC", 10)
    monkeypatch.setenv("OPENCLAW_TIMEOUT", "10")
    monkeypatch.setenv("OPENCLAW_NO_OUTPUT_TIMEOUT", "10")
    monkeypatch.setenv("OPENCLAW_MAX_STDOUT_BYTES", "16384")

    code = f"""
import os, time
if os.fork() == 0:
    with open({str(pid_file)!r}, "w", encoding="utf-8") as fh:
        fh.write(str(os.getpid()))
    time.sleep(0.1)
    while True:
        try:
            os.write(1, b"x" * 8192)
        except BrokenPipeError:
            time.sleep(30)
os._exit(0)
"""
    _, stdout, _ = runner.OpenClawExternalAgent._sync_run_openclaw(
        [sys.executable, "-c", code]
    )
    assert len(stdout) > 16384
    assert pid_file.is_file()
    descendant_pid = int(pid_file.read_text(encoding="utf-8").strip())
    try:
        assert _wait_pid_dead(
            descendant_pid
        ), f"descendant pid {descendant_pid} leaked after stdout cap"
    finally:
        _cleanup_pid(descendant_pid)


def test_kill_process_tree_kills_group_before_leader_without_explicit_pgid(
    runner: Any, tmp_path: Path
) -> None:
    pid_file = tmp_path / "grandchild.pid"
    code = f"""
import os, time
if os.fork() == 0:
    with open({str(pid_file)!r}, "w", encoding="utf-8") as fh:
        fh.write(str(os.getpid()))
    time.sleep(30)
    os._exit(0)
time.sleep(30)
"""
    proc = subprocess.Popen(
        [sys.executable, "-c", code],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    descendant_pid: int | None = None
    try:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not (
            pid_file.is_file() and pid_file.read_text(encoding="utf-8").strip()
        ):
            time.sleep(0.02)
        assert pid_file.is_file()
        descendant_pid = int(pid_file.read_text(encoding="utf-8").strip())

        runner._kill_process_tree(proc)
        proc.wait(timeout=5)
        assert _wait_pid_dead(
            descendant_pid
        ), f"descendant pid {descendant_pid} leaked on direct _kill_process_tree"
    finally:
        if descendant_pid is not None:
            _cleanup_pid(descendant_pid)
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()


def test_kill_process_tree_never_signals_caller_process_group(
    runner: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    killpg_calls: list[tuple[int, int]] = []
    monkeypatch.setattr(
        runner.os, "killpg", lambda pgid, sig: killpg_calls.append((pgid, sig))
    )

    class _DummyProc:
        pid = os.getpgrp()
        killed = False

        def kill(self) -> None:
            self.killed = True

    proc = _DummyProc()
    runner._kill_process_tree(proc, pgid=os.getpgrp())
    assert killpg_calls == []
    assert proc.killed is True
