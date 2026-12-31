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

"""Regression tests for parallel mock service process-group isolation and readiness bounds."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import yaml

from ce_runner import parallel


def _write_task(tmp_path: Path, services: list[dict[str, object]]) -> Path:
    task_path = tmp_path / "tasks" / "T001" / "task.yaml"
    task_path.parent.mkdir(parents=True, exist_ok=True)
    task_path.write_text(yaml.safe_dump({"services": services}), encoding="utf-8")
    return task_path


def _is_pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _force_cleanup_pids(*pids: int | None) -> None:
    sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
    for pid in pids:
        if isinstance(pid, int) and pid > 0:
            try:
                os.kill(pid, sigkill)
            except OSError:
                pass


def _write_spawner_script(
    script_path: Path,
    parent_info: Path,
    grandchild_info: Path,
    *,
    grandchild_ignore_sigterm: bool = False,
    parent_ignore_sigterm: bool = False,
    parent_exit_code: int | None = None,
) -> None:
    grandchild_code = (
        "import json, os, pathlib, signal, sys, time\n"
        + (
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            if grandchild_ignore_sigterm
            else ""
        )
        + "out = pathlib.Path(sys.argv[1])\n"
        + "tmp = out.with_suffix('.tmp')\n"
        + "tmp.write_text(json.dumps({'pid': os.getpid(), 'pgid': os.getpgrp()}), encoding='utf-8')\n"
        + "tmp.replace(out)\n"
        + "time.sleep(60)\n"
    )
    parent_code = (
        "import json, os, pathlib, signal, subprocess, sys, time\n"
        + (
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            if parent_ignore_sigterm
            else ""
        )
        + f"parent_out = pathlib.Path({str(parent_info)!r})\n"
        + f"grandchild_out = pathlib.Path({str(grandchild_info)!r})\n"
        + f"gc = subprocess.Popen([sys.executable, '-c', {grandchild_code!r}, str(grandchild_out)], "
        + "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        + "deadline = time.monotonic() + 5.0\n"
        + "while not grandchild_out.exists() and time.monotonic() < deadline:\n"
        + "    time.sleep(0.01)\n"
        + "tmp = parent_out.with_suffix('.tmp')\n"
        + "tmp.write_text(json.dumps({'pid': os.getpid(), 'pgid': os.getpgrp(), 'child_pid': gc.pid}), encoding='utf-8')\n"
        + "tmp.replace(parent_out)\n"
        + (
            f"sys.exit({parent_exit_code})\n"
            if parent_exit_code is not None
            else "time.sleep(60)\n"
        )
    )
    script_path.write_text(parent_code, encoding="utf-8")


def _wait_for_json(path: Path, timeout: float = 5.0) -> dict[str, int]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {path}")


def _wait_until_dead(pid: int, timeout: float = 1.5) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _is_pid_alive(pid):
            return True
        time.sleep(0.02)
    return not _is_pid_alive(pid)


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group isolation test")
def test_posix_readiness_timeout_reaps_isolated_pgid_and_grandchild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent_info = tmp_path / "parent.json"
    grandchild_info = tmp_path / "grandchild.json"
    script = tmp_path / "svc_timeout.py"
    _write_spawner_script(script, parent_info, grandchild_info)

    task_yaml = _write_task(
        tmp_path,
        [
            {
                "name": "svc-timeout",
                "port": 19105,
                "command": [sys.executable, str(script)],
                "health_check": "http://127.0.0.1:19105/health",
                "health_check_method": "GET",
                "ready_timeout": 0.4,
            }
        ],
    )

    calls = {"n": 0}

    def fake_probe(url: str, method: str, timeout: float):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionError("not started yet")
        _wait_for_json(grandchild_info, timeout=5.0)
        return SimpleNamespace(status_code=503)

    monkeypatch.setattr(parallel, "_probe_health", fake_probe)

    parent_pid: int | None = None
    grandchild_pid: int | None = None
    try:
        with pytest.raises(RuntimeError, match="failed to become healthy within 0.4s"):
            parallel.start_mock_services_with_offset(
                str(task_yaml), str(task_yaml.parent), 0
            )
        p_data = _wait_for_json(parent_info)
        g_data = _wait_for_json(grandchild_info)
        parent_pid = p_data["pid"]
        grandchild_pid = g_data["pid"]

        assert p_data["pgid"] == parent_pid != os.getpgrp()
        assert g_data["pgid"] == parent_pid
        assert _wait_until_dead(parent_pid), f"parent {parent_pid} still alive"
        assert _wait_until_dead(grandchild_pid), f"grandchild {grandchild_pid} leaked"
    finally:
        _force_cleanup_pids(grandchild_pid, parent_pid)


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group isolation test")
def test_posix_second_service_failure_reaps_isolated_pgid_and_grandchild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent_info = tmp_path / "parent.json"
    grandchild_info = tmp_path / "grandchild.json"
    script = tmp_path / "svc1.py"
    _write_spawner_script(script, parent_info, grandchild_info)

    task_yaml = _write_task(
        tmp_path,
        [
            {
                "name": "svc1",
                "port": 19100,
                "command": [sys.executable, str(script)],
                "health_check": "http://127.0.0.1:19100/health",
                "health_check_method": "GET",
                "ready_timeout": 10,
            },
            {
                "name": "svc2",
                "port": 19101,
                "command": [sys.executable, "-c", "raise SystemExit(7)"],
                "health_check": "http://127.0.0.1:19101/health",
                "health_check_method": "GET",
                "ready_timeout": 5,
            },
        ],
    )

    svc1_probes = {"n": 0}

    def fake_probe(url: str, method: str, timeout: float):
        if ":19150/" in url:
            svc1_probes["n"] += 1
            if svc1_probes["n"] == 1:
                raise ConnectionError("not started yet")
            if parent_info.exists() and grandchild_info.exists():
                return SimpleNamespace(status_code=200)
            return SimpleNamespace(status_code=503)
        raise ConnectionError("svc2 down")

    monkeypatch.setattr(parallel, "_probe_health", fake_probe)

    parent_pid: int | None = None
    grandchild_pid: int | None = None
    try:
        with pytest.raises(RuntimeError, match="svc2.*exited prematurely with code 7"):
            parallel.start_mock_services_with_offset(
                str(task_yaml), str(task_yaml.parent), 50
            )
        p_data = _wait_for_json(parent_info)
        g_data = _wait_for_json(grandchild_info)
        parent_pid = p_data["pid"]
        grandchild_pid = g_data["pid"]

        caller_pgid = os.getpgrp()
        assert p_data["pgid"] == parent_pid
        assert p_data["pgid"] != caller_pgid
        assert g_data["pgid"] == parent_pid
        assert _wait_until_dead(parent_pid), f"parent {parent_pid} still alive"
        assert _wait_until_dead(grandchild_pid), f"grandchild {grandchild_pid} leaked"
    finally:
        _force_cleanup_pids(grandchild_pid, parent_pid)


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group isolation test")
def test_posix_sigterm_ignoring_grandchild_killed_on_interrupt_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent_info = tmp_path / "parent.json"
    grandchild_info = tmp_path / "grandchild.json"
    script = tmp_path / "svc_sigign_gc.py"
    _write_spawner_script(
        script,
        parent_info,
        grandchild_info,
        grandchild_ignore_sigterm=True,
    )

    task_yaml = _write_task(
        tmp_path,
        [
            {
                "name": "svc-gc-ign",
                "port": 19110,
                "command": [sys.executable, str(script)],
                "health_check": "http://127.0.0.1:19110/health",
                "health_check_method": "GET",
                "ready_timeout": 10,
            }
        ],
    )

    calls = {"n": 0}

    def fake_probe(url: str, method: str, timeout: float):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionError("not started yet")
        if parent_info.exists() and grandchild_info.exists():
            raise KeyboardInterrupt("simulated ctrl-c")
        return SimpleNamespace(status_code=503)

    monkeypatch.setattr(parallel, "_probe_health", fake_probe)

    parent_pid: int | None = None
    grandchild_pid: int | None = None
    try:
        with pytest.raises(KeyboardInterrupt, match="simulated ctrl-c"):
            parallel.start_mock_services_with_offset(
                str(task_yaml), str(task_yaml.parent), 0
            )
        p_data = _wait_for_json(parent_info)
        g_data = _wait_for_json(grandchild_info)
        parent_pid = p_data["pid"]
        grandchild_pid = g_data["pid"]

        assert p_data["pgid"] == parent_pid != os.getpgrp()
        assert g_data["pgid"] == parent_pid
        assert _wait_until_dead(parent_pid), f"parent {parent_pid} still alive"
        assert _wait_until_dead(grandchild_pid), (
            f"SIGTERM-ignoring grandchild {grandchild_pid} leaked"
        )
    finally:
        _force_cleanup_pids(grandchild_pid, parent_pid)


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group isolation test")
def test_posix_premature_exit_parent_still_kills_sigterm_ignoring_grandchild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent_info = tmp_path / "parent.json"
    grandchild_info = tmp_path / "grandchild.json"
    script = tmp_path / "svc_early_exit.py"
    _write_spawner_script(
        script,
        parent_info,
        grandchild_info,
        grandchild_ignore_sigterm=True,
        parent_exit_code=9,
    )

    task_yaml = _write_task(
        tmp_path,
        [
            {
                "name": "svc-early",
                "port": 19120,
                "command": [sys.executable, str(script)],
                "health_check": "http://127.0.0.1:19120/health",
                "health_check_method": "GET",
                "ready_timeout": 10,
            }
        ],
    )

    monkeypatch.setattr(
        parallel,
        "_probe_health",
        lambda url, method, timeout: SimpleNamespace(status_code=503),
    )

    parent_pid: int | None = None
    grandchild_pid: int | None = None
    try:
        with pytest.raises(RuntimeError, match="exited prematurely with code 9"):
            parallel.start_mock_services_with_offset(
                str(task_yaml), str(task_yaml.parent), 0
            )
        p_data = _wait_for_json(parent_info)
        g_data = _wait_for_json(grandchild_info)
        parent_pid = p_data["pid"]
        grandchild_pid = g_data["pid"]

        assert p_data["pgid"] == parent_pid != os.getpgrp()
        assert g_data["pgid"] == parent_pid
        assert _wait_until_dead(grandchild_pid), (
            f"orphan grandchild {grandchild_pid} survived premature parent exit"
        )
    finally:
        _force_cleanup_pids(grandchild_pid, parent_pid)


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group isolation test")
def test_posix_sigterm_ignoring_parent_and_grandchild_escalate_to_sigkill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent_info = tmp_path / "parent.json"
    grandchild_info = tmp_path / "grandchild.json"
    script = tmp_path / "svc_both_ign.py"
    _write_spawner_script(
        script,
        parent_info,
        grandchild_info,
        grandchild_ignore_sigterm=True,
        parent_ignore_sigterm=True,
    )

    task_yaml = _write_task(
        tmp_path,
        [
            {
                "name": "svc-both-ign",
                "port": 19130,
                "command": [sys.executable, str(script)],
                "health_check": "http://127.0.0.1:19130/health",
                "health_check_method": "GET",
                "ready_timeout": 10,
            }
        ],
    )

    calls = {"n": 0}

    def fake_probe(url: str, method: str, timeout: float):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionError("not started yet")
        if parent_info.exists() and grandchild_info.exists():
            raise KeyboardInterrupt("stop now")
        return SimpleNamespace(status_code=503)

    monkeypatch.setattr(parallel, "_probe_health", fake_probe)

    parent_pid: int | None = None
    grandchild_pid: int | None = None
    try:
        with pytest.raises(KeyboardInterrupt, match="stop now"):
            parallel.start_mock_services_with_offset(
                str(task_yaml), str(task_yaml.parent), 0
            )
        p_data = _wait_for_json(parent_info)
        g_data = _wait_for_json(grandchild_info)
        parent_pid = p_data["pid"]
        grandchild_pid = g_data["pid"]

        assert p_data["pgid"] == parent_pid != os.getpgrp()
        assert g_data["pgid"] == parent_pid
        assert _wait_until_dead(parent_pid), f"parent {parent_pid} survived SIGKILL"
        assert _wait_until_dead(grandchild_pid), (
            f"grandchild {grandchild_pid} survived SIGKILL"
        )
    finally:
        _force_cleanup_pids(grandchild_pid, parent_pid)


def test_posix_passes_start_new_session_and_windows_omits_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task_yaml = _write_task(
        tmp_path,
        [{"name": "svc", "port": 9100, "command": "python server.py"}],
    )

    proc = MagicMock()
    proc.poll.return_value = None

    monkeypatch.setattr(
        parallel,
        "os",
        SimpleNamespace(name="posix", environ=os.environ, path=os.path),
    )
    with patch.object(parallel.subprocess, "Popen", return_value=proc) as popen_posix:
        parallel.start_mock_services_with_offset(str(task_yaml), str(task_yaml.parent), 0)
    assert popen_posix.call_args.kwargs.get("start_new_session") is True

    monkeypatch.setattr(
        parallel,
        "os",
        SimpleNamespace(name="nt", environ=os.environ, path=os.path),
    )
    with patch.object(parallel.subprocess, "Popen", return_value=proc) as popen_nt:
        parallel.start_mock_services_with_offset(str(task_yaml), str(task_yaml.parent), 0)
    assert "start_new_session" not in popen_nt.call_args.kwargs


@pytest.mark.skipif(os.name == "nt", reason="POSIX os.killpg test")
def test_terminate_spawned_uses_killpg_only_for_isolated_pgid_and_spares_caller_pgid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    caller_pgid = os.getpgrp()
    isolated_pid = caller_pgid + 12345

    # Case 1: Caller-shared PGID -> os.killpg MUST NEVER be called; falls back to PID.
    shared_proc = MagicMock()
    shared_proc.pid = isolated_pid
    shared_proc.wait.side_effect = [
        subprocess.TimeoutExpired(cmd="svc", timeout=3),
        0,
    ]
    killpg_shared = MagicMock(
        side_effect=AssertionError("os.killpg must never target caller PGID")
    )
    monkeypatch.setattr(parallel.os, "getpgid", lambda _pid: caller_pgid)
    monkeypatch.setattr(parallel.os, "getpgrp", lambda: caller_pgid)
    monkeypatch.setattr(parallel.os, "killpg", killpg_shared)

    parallel._terminate_spawned([shared_proc])

    killpg_shared.assert_not_called()
    shared_proc.terminate.assert_called_once_with()
    shared_proc.kill.assert_called_once_with()

    # Case 2: Isolated PGID (pgid == pid != caller_pgid) -> killpg SIGTERM then SIGKILL.
    isolated_proc = MagicMock()
    isolated_proc.pid = isolated_pid
    isolated_proc.wait.side_effect = [
        subprocess.TimeoutExpired(cmd="svc", timeout=3),
        0,
    ]
    killpg_isolated = MagicMock()
    monkeypatch.setattr(parallel.os, "getpgid", lambda _pid: isolated_pid)
    monkeypatch.setattr(parallel.os, "killpg", killpg_isolated)

    parallel._terminate_spawned([isolated_proc])

    assert killpg_isolated.call_args_list == [
        ((isolated_pid, signal.SIGTERM), {}),
        ((isolated_pid, signal.SIGKILL), {}),
    ]
    isolated_proc.terminate.assert_not_called()
    isolated_proc.kill.assert_not_called()
    assert isolated_proc.wait.call_args_list == [
        ((), {"timeout": 3}),
        ((), {"timeout": 2}),
    ]


@pytest.mark.parametrize("bad_offset", [-1, -50, -9100])
def test_start_rejects_negative_port_offset_before_spawning(
    tmp_path: Path, bad_offset: int
) -> None:
    task_yaml = _write_task(
        tmp_path,
        [
            {
                "name": "svc",
                "port": 9100,
                "command": "python server.py",
                "health_check": "http://127.0.0.1:9100/health",
            }
        ],
    )
    with (
        patch.object(parallel.subprocess, "Popen") as popen,
        patch.object(parallel, "_probe_health") as probe,
    ):
        with pytest.raises(ValueError, match="port_offset must be non-negative"):
            parallel.start_mock_services_with_offset(
                str(task_yaml), str(task_yaml.parent), bad_offset
            )
    popen.assert_not_called()
    probe.assert_not_called()


def test_readiness_loop_clamps_probe_timeout_and_sleep_to_remaining_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Subcase A: ready_timeout=0.25 -> probe timeout clamped to 0.25, sleep to 0.17.
    task_a = _write_task(
        tmp_path / "a",
        [
            {
                "name": "svc-a",
                "port": 9100,
                "command": "python server.py",
                "health_check": "http://127.0.0.1:9100/health",
                "health_check_method": "GET",
                "ready_timeout": 0.25,
            }
        ],
    )
    now = {"t": 100.0}
    probe_timeouts: list[float] = []
    sleep_durations: list[float] = []

    def fake_monotonic() -> float:
        return now["t"]

    def fake_sleep(seconds: float) -> None:
        sleep_durations.append(seconds)
        now["t"] += seconds

    probe_idx = {"n": 0}

    def fake_probe(url: str, method: str, timeout: float):
        probe_idx["n"] += 1
        if probe_idx["n"] == 1:
            raise ConnectionError("not running")
        probe_timeouts.append(timeout)
        now["t"] += 0.08
        return SimpleNamespace(status_code=503)

    proc = MagicMock()
    proc.poll.return_value = None
    monkeypatch.setattr(parallel.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(parallel.time, "sleep", fake_sleep)
    monkeypatch.setattr(parallel, "_probe_health", fake_probe)
    monkeypatch.setattr(parallel.subprocess, "Popen", lambda *a, **k: proc)

    with pytest.raises(RuntimeError, match="failed to become healthy within 0.25s"):
        parallel.start_mock_services_with_offset(str(task_a), str(task_a.parent), 0)

    assert probe_timeouts == [pytest.approx(0.25)]
    assert sleep_durations == [pytest.approx(0.17)]
    assert now["t"] == pytest.approx(100.25)

    # Subcase B: ready_timeout=0.02 -> probe timeout floored at 0.05, sleep skipped.
    task_b = _write_task(
        tmp_path / "b",
        [
            {
                "name": "svc-b",
                "port": 9101,
                "command": "python server.py",
                "health_check": "http://127.0.0.1:9101/health",
                "health_check_method": "GET",
                "ready_timeout": 0.02,
            }
        ],
    )
    now["t"] = 200.0
    probe_timeouts.clear()
    sleep_durations.clear()
    probe_idx["n"] = 0

    with pytest.raises(RuntimeError, match="failed to become healthy within 0.02s"):
        parallel.start_mock_services_with_offset(str(task_b), str(task_b.parent), 0)

    assert probe_timeouts == [pytest.approx(0.05)]
    assert sleep_durations == []

    # Subcase C: ready_timeout=2.6 -> initial 2.0/0.5 clamps smoothly near deadline.
    task_c = _write_task(
        tmp_path / "c",
        [
            {
                "name": "svc-c",
                "port": 9102,
                "command": "python server.py",
                "health_check": "http://127.0.0.1:9102/health",
                "health_check_method": "GET",
                "ready_timeout": 2.6,
            }
        ],
    )
    now["t"] = 300.0
    probe_timeouts.clear()
    sleep_durations.clear()
    probe_idx["n"] = 0

    def fake_probe_c(url: str, method: str, timeout: float):
        probe_idx["n"] += 1
        if probe_idx["n"] == 1:
            raise ConnectionError("not running")
        probe_timeouts.append(timeout)
        now["t"] += 0.7
        return SimpleNamespace(status_code=503)

    monkeypatch.setattr(parallel, "_probe_health", fake_probe_c)

    with pytest.raises(RuntimeError, match="failed to become healthy within 2.6s"):
        parallel.start_mock_services_with_offset(str(task_c), str(task_c.parent), 0)

    # Iter 1: rem=2.6 -> probe=2.0 (+0.7 -> 300.7), rem=1.9 -> sleep=0.5 (301.2)
    # Iter 2: rem=1.4 -> probe=1.4 (+0.7 -> 301.9), rem=0.7 -> sleep=0.5 (302.4)
    # Iter 3: rem=0.2 -> probe=0.2 (+0.7 -> 303.1), rem=-0.5 -> skip sleep & break
    assert probe_timeouts == [
        pytest.approx(2.0),
        pytest.approx(1.4),
        pytest.approx(0.2),
    ]
    assert sleep_durations == [pytest.approx(0.5), pytest.approx(0.5)]
