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

"""Regression tests for MockServiceManager process-group isolation and stop_all safety."""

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

from ce_runner import mcp_mock_services
from ce_runner.mcp_mock_services import MockServiceManager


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
        if isinstance(pid, int) and pid > 1:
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


def _wait_until_dead(pid: int, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _is_pid_alive(pid):
            return True
        time.sleep(0.02)
    return not _is_pid_alive(pid)


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group isolation test")
def test_posix_stop_all_reaps_isolated_leader_and_cooperative_grandchild(
    tmp_path: Path,
) -> None:
    parent_info = tmp_path / "parent.json"
    grandchild_info = tmp_path / "grandchild.json"
    script = tmp_path / "svc_coop.py"
    _write_spawner_script(script, parent_info, grandchild_info)

    task_yaml = _write_task(
        tmp_path,
        [{"name": "svc-coop", "port": 19200, "command": [sys.executable, str(script)]}],
    )
    mgr = MockServiceManager(task_yaml)

    parent_pid: int | None = None
    grandchild_pid: int | None = None
    try:
        mgr.start_all()
        p_data = _wait_for_json(parent_info)
        g_data = _wait_for_json(grandchild_info)
        parent_pid = p_data["pid"]
        grandchild_pid = g_data["pid"]

        assert len(mgr.processes) == 1
        assert p_data["pgid"] == parent_pid != os.getpgrp()
        assert g_data["pgid"] == parent_pid
        assert mgr._process_pgids.get(id(mgr.processes[0])) == parent_pid

        mgr.stop_all()

        assert mgr.processes == []
        assert mgr._process_pgids == {}
        assert _wait_until_dead(parent_pid), f"parent {parent_pid} still alive"
        assert _wait_until_dead(grandchild_pid), f"grandchild {grandchild_pid} leaked"
    finally:
        try:
            mgr.stop_all()
        finally:
            _force_cleanup_pids(grandchild_pid, parent_pid)


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group isolation test")
def test_posix_stop_all_escalates_sigkill_for_sigterm_ignoring_grandchild(
    tmp_path: Path,
) -> None:
    parent_info = tmp_path / "parent.json"
    grandchild_info = tmp_path / "grandchild.json"
    script = tmp_path / "svc_gc_ign.py"
    _write_spawner_script(
        script,
        parent_info,
        grandchild_info,
        grandchild_ignore_sigterm=True,
    )

    task_yaml = _write_task(
        tmp_path,
        [{"name": "svc-gc-ign", "port": 19201, "command": [sys.executable, str(script)]}],
    )
    mgr = MockServiceManager(task_yaml)

    parent_pid: int | None = None
    grandchild_pid: int | None = None
    try:
        mgr.start_all()
        p_data = _wait_for_json(parent_info)
        g_data = _wait_for_json(grandchild_info)
        parent_pid = p_data["pid"]
        grandchild_pid = g_data["pid"]

        assert p_data["pgid"] == parent_pid != os.getpgrp()
        assert g_data["pgid"] == parent_pid

        mgr.stop_all()

        assert mgr.processes == []
        assert mgr._process_pgids == {}
        assert _wait_until_dead(parent_pid), f"parent {parent_pid} still alive"
        assert _wait_until_dead(grandchild_pid), (
            f"SIGTERM-ignoring grandchild {grandchild_pid} leaked"
        )
    finally:
        try:
            mgr.stop_all()
        finally:
            _force_cleanup_pids(grandchild_pid, parent_pid)


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group isolation test")
def test_posix_stop_all_escalates_sigkill_for_sigterm_ignoring_leader_and_grandchild(
    tmp_path: Path,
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
        [{"name": "svc-both-ign", "port": 19202, "command": [sys.executable, str(script)]}],
    )
    mgr = MockServiceManager(task_yaml)

    parent_pid: int | None = None
    grandchild_pid: int | None = None
    try:
        mgr.start_all()
        p_data = _wait_for_json(parent_info)
        g_data = _wait_for_json(grandchild_info)
        parent_pid = p_data["pid"]
        grandchild_pid = g_data["pid"]

        assert p_data["pgid"] == parent_pid != os.getpgrp()
        assert g_data["pgid"] == parent_pid

        mgr.stop_all()

        assert mgr.processes == []
        assert mgr._process_pgids == {}
        assert _wait_until_dead(parent_pid), f"parent {parent_pid} survived SIGKILL"
        assert _wait_until_dead(grandchild_pid), (
            f"grandchild {grandchild_pid} survived SIGKILL"
        )
    finally:
        try:
            mgr.stop_all()
        finally:
            _force_cleanup_pids(grandchild_pid, parent_pid)


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group isolation test")
def test_posix_start_all_failure_on_second_service_reaps_first_pgid_and_grandchild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent_info = tmp_path / "parent.json"
    grandchild_info = tmp_path / "grandchild.json"
    script = tmp_path / "svc1.py"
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
                "name": "svc1",
                "port": 19210,
                "command": [sys.executable, str(script)],
                "health_check": "http://127.0.0.1:19210/health",
                "health_check_method": "GET",
                "ready_timeout": 10,
            },
            {
                "name": "svc2",
                "port": 19211,
                "command": [sys.executable, "-c", "raise SystemExit(7)"],
                "health_check": "http://127.0.0.1:19211/health",
                "health_check_method": "GET",
                "ready_timeout": 5,
            },
        ],
    )
    mgr = MockServiceManager(task_yaml)

    svc1_checks = {"n": 0}

    def fake_is_healthy(url: str, method: str = "POST") -> bool:
        if ":19210/" in url:
            svc1_checks["n"] += 1
            if svc1_checks["n"] == 1:
                return False
            return parent_info.exists() and grandchild_info.exists()
        return False

    monkeypatch.setattr(mgr, "_is_healthy", fake_is_healthy)

    parent_pid: int | None = None
    grandchild_pid: int | None = None
    try:
        with pytest.raises(RuntimeError, match="svc2.*exited prematurely with code 7"):
            mgr.start_all()

        p_data = _wait_for_json(parent_info)
        g_data = _wait_for_json(grandchild_info)
        parent_pid = p_data["pid"]
        grandchild_pid = g_data["pid"]

        assert p_data["pgid"] == parent_pid != os.getpgrp()
        assert g_data["pgid"] == parent_pid
        assert mgr.processes == []
        assert mgr._process_pgids == {}
        assert _wait_until_dead(parent_pid), f"svc1 parent {parent_pid} still alive"
        assert _wait_until_dead(grandchild_pid), (
            f"svc1 grandchild {grandchild_pid} leaked after svc2 failure"
        )
    finally:
        try:
            mgr.stop_all()
        finally:
            _force_cleanup_pids(grandchild_pid, parent_pid)


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group isolation test")
def test_posix_premature_leader_exit_still_reaps_orphan_sigterm_ignoring_grandchild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent_info = tmp_path / "parent.json"
    grandchild_info = tmp_path / "grandchild.json"
    script = tmp_path / "svc_early.py"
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
                "port": 19220,
                "command": [sys.executable, str(script)],
                "health_check": "http://127.0.0.1:19220/health",
                "health_check_method": "GET",
                "ready_timeout": 10,
            }
        ],
    )
    mgr = MockServiceManager(task_yaml)
    monkeypatch.setattr(mgr, "_is_healthy", lambda url, method="POST": False)

    parent_pid: int | None = None
    grandchild_pid: int | None = None
    try:
        with pytest.raises(RuntimeError, match="exited prematurely with code 9"):
            mgr.start_all()

        p_data = _wait_for_json(parent_info)
        g_data = _wait_for_json(grandchild_info)
        parent_pid = p_data["pid"]
        grandchild_pid = g_data["pid"]

        assert p_data["pgid"] == parent_pid != os.getpgrp()
        assert g_data["pgid"] == parent_pid
        assert mgr.processes == []
        assert mgr._process_pgids == {}
        assert _wait_until_dead(grandchild_pid), (
            f"orphan grandchild {grandchild_pid} survived premature leader exit"
        )
    finally:
        try:
            mgr.stop_all()
        finally:
            _force_cleanup_pids(grandchild_pid, parent_pid)


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group isolation test")
def test_posix_keyboard_interrupt_mid_stop_all_still_reaps_remaining_service_and_clears(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    p1_info = tmp_path / "p1.json"
    g1_info = tmp_path / "g1.json"
    s1 = tmp_path / "svc1.py"
    _write_spawner_script(
        s1, p1_info, g1_info, grandchild_ignore_sigterm=True
    )

    p2_info = tmp_path / "p2.json"
    g2_info = tmp_path / "g2.json"
    s2 = tmp_path / "svc2.py"
    # Leader ignores SIGTERM so stop_all() is guaranteed to enter the wait loop on svc2.
    _write_spawner_script(
        s2, p2_info, g2_info, parent_ignore_sigterm=True, grandchild_ignore_sigterm=True
    )

    task_yaml = _write_task(
        tmp_path,
        [
            {"name": "svc1", "port": 19230, "command": [sys.executable, str(s1)]},
            {"name": "svc2", "port": 19231, "command": [sys.executable, str(s2)]},
        ],
    )
    mgr = MockServiceManager(task_yaml)

    pids: list[int | None] = []
    try:
        mgr.start_all()
        d_p1 = _wait_for_json(p1_info)
        d_g1 = _wait_for_json(g1_info)
        d_p2 = _wait_for_json(p2_info)
        d_g2 = _wait_for_json(g2_info)
        pids.extend([d_p1["pid"], d_g1["pid"], d_p2["pid"], d_g2["pid"]])

        assert d_p1["pgid"] == d_p1["pid"] != os.getpgrp()
        assert d_p2["pgid"] == d_p2["pid"] != os.getpgrp()
        assert d_p1["pgid"] != d_p2["pgid"]

        real_sleep = mcp_mock_services.time.sleep
        fired = {"done": False}

        def interrupt_once(seconds: float) -> None:
            if not fired["done"]:
                fired["done"] = True
                raise KeyboardInterrupt("ctrl-c during svc2 teardown")
            real_sleep(seconds)

        monkeypatch.setattr(mcp_mock_services.time, "sleep", interrupt_once)

        with pytest.raises(KeyboardInterrupt, match="ctrl-c during svc2 teardown"):
            mgr.stop_all()

        assert fired["done"] is True
        assert mgr.processes == []
        assert mgr._process_pgids == {}
        assert _wait_until_dead(d_p2["pid"]), "svc2 leader survived interrupted stop_all"
        assert _wait_until_dead(d_g2["pid"]), "svc2 grandchild survived interrupted stop_all"
        assert _wait_until_dead(d_p1["pid"]), "svc1 leader was not reaped after svc2 interrupt"
        assert _wait_until_dead(d_g1["pid"]), "svc1 grandchild was not reaped after svc2 interrupt"
    finally:
        _force_cleanup_pids(*pids)


def test_stop_all_base_exception_stops_all_remaining_clears_and_reraises_first(
    tmp_path: Path,
) -> None:
    task_yaml = _write_task(tmp_path, [])
    mgr = MockServiceManager(task_yaml)

    proc1 = MagicMock()
    proc2 = MagicMock()
    proc3 = MagicMock()

    proc3.wait.side_effect = [KeyboardInterrupt("first-interrupt"), 0]
    proc2.terminate.side_effect = KeyboardInterrupt("second-interrupt")
    proc1.wait.return_value = 0

    mgr.processes = [proc1, proc2, proc3]
    mgr._process_pgids = {id(proc1): 0}  # invalid placeholder cleared in finally

    with pytest.raises(KeyboardInterrupt, match="first-interrupt"):
        mgr.stop_all()

    proc3.terminate.assert_called_once_with()
    proc3.kill.assert_called_once_with()
    proc2.terminate.assert_called_once_with()
    proc2.kill.assert_called_once_with()
    proc1.terminate.assert_called_once_with()
    proc1.wait.assert_called_once_with(timeout=3)
    assert mgr.processes == []
    assert mgr._process_pgids == {}


def test_start_service_passes_start_new_session_on_posix_and_create_new_process_group_on_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task_yaml = _write_task(
        tmp_path,
        [{"name": "svc", "port": 9100, "command": "python server.py"}],
    )

    proc = MagicMock()
    proc.poll.return_value = None

    mgr_posix = MockServiceManager(task_yaml)
    monkeypatch.setattr(
        mcp_mock_services,
        "os",
        SimpleNamespace(name="posix", environ=os.environ, path=os.path),
    )
    with patch.object(
        mcp_mock_services.subprocess, "Popen", return_value=proc
    ) as popen_posix:
        mgr_posix.start_all()
    assert popen_posix.call_args.kwargs.get("start_new_session") is True
    assert "creationflags" not in popen_posix.call_args.kwargs

    monkeypatch.undo()
    mgr_nt = MockServiceManager(task_yaml)
    monkeypatch.setattr(
        mcp_mock_services,
        "os",
        SimpleNamespace(name="nt", environ=os.environ, path=os.path),
    )
    monkeypatch.setattr(
        mcp_mock_services.subprocess,
        "CREATE_NEW_PROCESS_GROUP",
        0x00000200,
        raising=False,
    )
    with patch.object(
        mcp_mock_services.subprocess, "Popen", return_value=proc
    ) as popen_nt:
        mgr_nt.start_all()
    assert "start_new_session" not in popen_nt.call_args.kwargs
    assert popen_nt.call_args.kwargs.get("creationflags") == 0x00000200
    assert mgr_nt._process_pgids == {}


@pytest.mark.skipif(os.name == "nt", reason="POSIX os.killpg test")
def test_terminate_service_process_guards_caller_init_nonpositive_and_nonleader_pgids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    caller_pgid = os.getpgrp()
    isolated_pid = caller_pgid + 23456

    killpg_forbidden = MagicMock(
        side_effect=AssertionError("os.killpg must not be called for unowned/unsafe PGID")
    )
    monkeypatch.setattr(mcp_mock_services.os, "getpgrp", lambda: caller_pgid)
    monkeypatch.setattr(mcp_mock_services.os, "killpg", killpg_forbidden)

    for unsafe_pgid in (caller_pgid, 1, 0, -42, True, isolated_pid + 1, None):
        proc = MagicMock()
        proc.pid = isolated_pid
        proc.wait.side_effect = [
            subprocess.TimeoutExpired(cmd="svc", timeout=3),
            0,
        ]
        MockServiceManager._terminate_service_process(proc, unsafe_pgid)  # type: ignore[arg-type]
        killpg_forbidden.assert_not_called()
        proc.terminate.assert_called_once_with()
        proc.kill.assert_called_once_with()

    # Shared PGID at start_all()/stop_all() time must never record or signal caller PGID.
    task_yaml = _write_task(
        tmp_path,
        [{"name": "svc", "port": 9100, "command": "python server.py"}],
    )
    mgr = MockServiceManager(task_yaml)
    shared_proc = MagicMock()
    shared_proc.pid = isolated_pid
    shared_proc.poll.return_value = None
    shared_proc.wait.return_value = 0
    monkeypatch.setattr(mcp_mock_services.os, "getpgid", lambda _pid: caller_pgid)
    with patch.object(mcp_mock_services.subprocess, "Popen", return_value=shared_proc):
        mgr.start_all()
    assert mgr._process_pgids == {}
    mgr.stop_all()
    killpg_forbidden.assert_not_called()
    shared_proc.terminate.assert_called_once_with()

    # Isolated leader PGID (pgid == pid > 1 and != caller_pgid) uses killpg SIGTERM -> SIGKILL.
    isolated_proc = MagicMock()
    isolated_proc.pid = isolated_pid
    isolated_proc.wait.side_effect = [
        subprocess.TimeoutExpired(cmd="svc", timeout=3),
        0,
    ]
    killpg_isolated = MagicMock()
    monkeypatch.setattr(mcp_mock_services.os, "killpg", killpg_isolated)

    MockServiceManager._terminate_service_process(isolated_proc, isolated_pid)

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


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group isolation test")
def test_posix_stop_all_without_waitid_still_reaps_sigterm_ignoring_grandchild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent_info = tmp_path / "parent.json"
    grandchild_info = tmp_path / "grandchild.json"
    script = tmp_path / "svc_nowaitid.py"
    _write_spawner_script(
        script,
        parent_info,
        grandchild_info,
        grandchild_ignore_sigterm=True,
    )

    task_yaml = _write_task(
        tmp_path,
        [{"name": "svc-nowaitid", "port": 19240, "command": [sys.executable, str(script)]}],
    )
    mgr = MockServiceManager(task_yaml)
    monkeypatch.setattr(mcp_mock_services.os, "waitid", None, raising=False)

    parent_pid: int | None = None
    grandchild_pid: int | None = None
    try:
        mgr.start_all()
        p_data = _wait_for_json(parent_info)
        g_data = _wait_for_json(grandchild_info)
        parent_pid = p_data["pid"]
        grandchild_pid = g_data["pid"]

        assert p_data["pgid"] == parent_pid != os.getpgrp()
        assert g_data["pgid"] == parent_pid

        mgr.stop_all()

        assert mgr.processes == []
        assert mgr._process_pgids == {}
        assert _wait_until_dead(parent_pid), f"parent {parent_pid} still alive"
        assert _wait_until_dead(grandchild_pid), (
            f"grandchild {grandchild_pid} leaked when waitid is unavailable"
        )
    finally:
        try:
            mgr.stop_all()
        finally:
            _force_cleanup_pids(grandchild_pid, parent_pid)
