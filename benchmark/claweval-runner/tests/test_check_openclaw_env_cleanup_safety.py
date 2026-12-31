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

"""Regression tests for destructive cleanup in scripts/check_openclaw_env.py."""

from __future__ import annotations

import importlib.util
import os
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "check_openclaw_env.py"
_spec = importlib.util.spec_from_file_location("ce_check_env_cleanup_safety", SCRIPT_PATH)
CHECK_ENV = importlib.util.module_from_spec(_spec)
sys.modules["ce_check_env_cleanup_safety"] = CHECK_ENV
_spec.loader.exec_module(CHECK_ENV)


@pytest.mark.parametrize("home_val", [".", "relative-home"])
def test_cli_rejects_relative_home_without_touching_cwd(tmp_path: Path, home_val: str) -> None:
    cwd_cfg = tmp_path / ".openclaw" / "openclaw.json"
    cwd_cfg.parent.mkdir(parents=True)
    polluted = '{"agents": {"list": [{"id": "claweval-t1"}]}}\n'
    cwd_cfg.write_text(polluted, encoding="utf-8")
    cwd_ws = tmp_path / ".openclaw" / "workspace-claweval-t1"
    cwd_ws.mkdir()
    env = {**os.environ, "HOME": home_val, "USERPROFILE": home_val, "OPENCLAW_CONFIG": ""}
    res = subprocess.run([sys.executable, str(SCRIPT_PATH), "--fix"], cwd=tmp_path, env=env,
                         capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
    assert res.returncode == 2
    assert "home directory is unavailable or blank" in res.stderr
    assert "Checking" not in res.stdout and cwd_cfg.read_text(encoding="utf-8") == polluted and cwd_ws.is_dir()


def test_parse_ps_entries_rejects_non_ascii_and_underscore_pids() -> None:
    stdout = "  PID PPID CMD\n 1_23 1 a\n \u0661\u0662\u0663 1 b\n 456 1 c\n"
    assert [pid for pid, _, _ in CHECK_ENV._parse_ps_entries(stdout)] == [456]


def test_parse_ps_entries_keeps_unicode_line_separator_in_command() -> None:
    stdout = "  PID PPID CMD\n 700 1 python -c 'x\u2028 456 1 python mock_services/e'\n 800 1 python mock_services/r\n"
    entries = CHECK_ENV._parse_ps_entries(stdout)
    assert [pid for pid, _, _ in entries] == [700, 800] and entries[0][2].endswith("mock_services/e'")


@pytest.mark.skipif(os.name != "posix" or not hasattr(os, "killpg"), reason="POSIX process groups only")
def test_fix_processes_signals_owned_group_once_and_spares_shared_groups() -> None:
    rows = [
        "    1     0 /sbin/init",
        " 2201     1 uvicorn other_app:app",
        " 2101     1 python mock_services/gmail/server.py --port 9101",
        " 2102  2101 python -c 'import time; time.sleep(120)'",
    ]

    def ps(rows: list[str]) -> SimpleNamespace:
        return SimpleNamespace(returncode=0, stdout="\n".join(["  PID  PPID ARGS", *rows]) + "\n", stderr="")

    def run(pgids: dict[int, int]):
        kill_calls: list[tuple[int, int]] = []
        killpg_calls: list[tuple[int, int]] = []
        with (
            patch.object(CHECK_ENV.subprocess, "run", side_effect=[ps(rows), ps(rows[:2])]),
            patch.object(CHECK_ENV.os, "getpid", return_value=600),
            patch.object(CHECK_ENV.os, "getpgrp", return_value=9999),
            patch.object(CHECK_ENV.os, "getpgid", side_effect=lambda pid: pgids[pid]),
            patch.object(CHECK_ENV.os, "killpg", side_effect=lambda g, s: killpg_calls.append((g, s))),
            patch.object(CHECK_ENV.os, "kill", side_effect=lambda p, s: kill_calls.append((p, s))),
            patch.object(CHECK_ENV.time, "sleep"),
        ):
            actions = CHECK_ENV._fix_processes()
        return actions, kill_calls, killpg_calls

    actions, kill_calls, killpg_calls = run({2101: 2101, 2102: 2101, 2201: 2201})
    assert killpg_calls == [(2101, signal.SIGTERM)] and kill_calls == []
    assert any("terminated pid=2102:" in a for a in actions)
    _, kill_calls, killpg_calls = run({2101: 2101, 2102: 2101, 2201: 2101})
    assert killpg_calls == []
    assert kill_calls == [(2101, signal.SIGTERM), (2102, signal.SIGTERM)]


@pytest.mark.skipif(os.name != "posix" or not hasattr(os, "killpg"), reason="POSIX process groups only")
def test_fix_processes_falls_back_to_per_pid_when_non_target_pgid_is_unknown() -> None:
    rows = ["    1     0 /sbin/init", " 2201     1 uvicorn other_app:app",
            " 2101     1 python mock_services/gmail/server.py --port 9101"]

    def ps(rs: list[str]) -> SimpleNamespace:
        return SimpleNamespace(returncode=0, stdout="\n".join(["  PID  PPID ARGS", *rs]) + "\n", stderr="")

    def getpgid(pid: int) -> int:
        if pid == 2201:
            raise PermissionError("denied")
        return 2101

    kill_calls: list[tuple[int, int]] = []
    killpg_calls: list[tuple[int, int]] = []
    with (
        patch.object(CHECK_ENV.subprocess, "run", side_effect=[ps(rows), ps(rows[:2])]),
        patch.object(CHECK_ENV.os, "getpid", return_value=600),
        patch.object(CHECK_ENV.os, "getpgrp", return_value=9999),
        patch.object(CHECK_ENV.os, "getpgid", side_effect=getpgid),
        patch.object(CHECK_ENV.os, "killpg", side_effect=lambda g, s: killpg_calls.append((g, s))),
        patch.object(CHECK_ENV.os, "kill", side_effect=lambda p, s: kill_calls.append((p, s))),
        patch.object(CHECK_ENV.time, "sleep"),
    ):
        actions = CHECK_ENV._fix_processes()

    assert killpg_calls == []
    assert kill_calls == [(2101, signal.SIGTERM)]
    assert any("terminated pid=2101:" in a for a in actions)
