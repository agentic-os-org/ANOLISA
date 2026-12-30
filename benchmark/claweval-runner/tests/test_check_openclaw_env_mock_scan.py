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

"""Offline unit tests for mock-service process scanning in check_openclaw_env.py."""

from __future__ import annotations

import importlib.util
import signal
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import pytest

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "check_openclaw_env.py"


@pytest.fixture(scope="module")
def check_env_mod() -> ModuleType:
    spec = importlib.util.spec_from_file_location("ce_check_env_mock_scan", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["ce_check_env_mock_scan"] = mod
    spec.loader.exec_module(mod)
    return mod


def _ps_result(header: str, rows: list[str], *, returncode: int = 0) -> SimpleNamespace:
    return SimpleNamespace(
        returncode=returncode,
        stdout="\n".join([header, *rows]) + "\n",
        stderr="",
    )


def test_scan_uses_wide_ps_flags_and_degrades_on_legacy_two_col_output(
    check_env_mod: ModuleType,
) -> None:
    wide_res = _ps_result(
        "  PID  PPID COMMAND",
        [
            "    1     0 /sbin/init",
            "  700     1 python scripts/check_openclaw_env.py",
            " 2201     1 python mock_services/gmail/server.py --port 9101",
        ],
    )
    with (
        patch.object(check_env_mod.subprocess, "run", return_value=wide_res) as mock_run,
        patch.object(check_env_mod.os, "getpid", return_value=700),
    ):
        found, err = check_env_mod._scan_mock_processes()

    assert err is None
    assert [pid for pid, _ in found] == [2201]
    assert mock_run.call_args.args[0] == ["ps", "-ww", "-eo", "pid,ppid,args"]
    assert mock_run.call_args.kwargs["encoding"] == "utf-8"
    assert mock_run.call_args.kwargs["errors"] == "replace"

    # Legacy 2-column mock output ("PID ARGS") still parses cleanly and spares PID 1 / self / tools.
    legacy_res = _ps_result(
        "  PID ARGS",
        [
            "    1 python mock_services/init/server.py",
            "  700 python mock_services/self/server.py",
            " 2201 python mock_services/gmail/server.py --port 9101",
            " 2202 /usr/bin/grep mock_services/gmail/server.py",
        ],
    )
    with (
        patch.object(check_env_mod.subprocess, "run", return_value=legacy_res),
        patch.object(check_env_mod.os, "getpid", return_value=700),
    ):
        legacy_found, legacy_err = check_env_mod._scan_mock_processes()

    assert legacy_err is None
    assert [pid for pid, _ in legacy_found] == [2201]


def test_scan_matches_long_service_exec_env_and_module_form_workers(
    check_env_mod: ModuleType,
) -> None:
    long_service_exec = (
        "/home/runner/workspace/AgenticOS-ANOLISA-2026/benchmark/claweval-runner/.venv/bin/python "
        "/home/runner/workspace/AgenticOS-ANOLISA-2026/benchmark/claweval-runner/src/ce_runner/_service_exec.py "
        "/home/runner/workspace/AgenticOS-ANOLISA-2026/benchmark/claweval-runner/.venv/bin/python "
        "/home/runner/workspace/claw-eval/mock_services/gmail/server.py --port 9101"
    )
    assert len(long_service_exec) > 120

    res = _ps_result(
        "  PID  PPID ARGS",
        [
            f" 3001     1 {long_service_exec}",
            " 3002     1 python mock_services/gmail/server.py --port 9102",
            " 3003     1 env FOO=1 BAR=2 /usr/bin/python3 mock_services/contacts/server.py --port 9103",
            " 3004     1 python -m mock_services.gmail.server --port 9104",
            " 3005     1 uvicorn mock_services.slack.server:app --host 127.0.0.1 --port 9105",
            r" 3006     1 python mock_services\calendar\server.py --port 9106",
        ],
    )
    with (
        patch.object(check_env_mod.subprocess, "run", return_value=res),
        patch.object(check_env_mod.os, "getpid", return_value=99999),
    ):
        found, err = check_env_mod._scan_mock_processes()

    assert err is None
    assert [pid for pid, _ in found] == [3001, 3002, 3003, 3004, 3005, 3006]
    assert found[0][1] == long_service_exec


def _mixed_process_rows(*, include_worker_1: bool = True, include_worker_2: bool = True) -> list[str]:
    rows = [
        "    1     0 python mock_services/init/server.py",
        '  500     1 sh -c "echo /opt/mock_services/gmail/server.py && bash -c check"',
        '  600   500 bash -c "python /opt/mock_services/gmail/server.py; python check_openclaw_env.py"',
        "  700   600 python scripts/check_openclaw_env.py --config /tmp/mock_services/openclaw.json",
        "  801     1 python -m ce_runner.mcp_mock_services --task-yaml /tmp/mock_services/task.yaml",
        "  802     1 /usr/bin/grep mock_services/gmail/server.py /var/log/claweval.log",
        "  803     1 rg mock_services/gmail/server.py",
        "  804     1 vim mock_services/gmail/server.py",
        "  805     1 git log -- mock_services/gmail/server.py",
        "  806     1 python -m pytest -k mock_services/gmail/server.py",
        "  807     1 python3 -m unittest tests/mock_services/test_gmail.py",
        "  808     1 env -u LANG FOO=1 /usr/bin/grep mock_services/gmail/server.py",
        "  809     1 env PYTHONPATH=/opt/mock_services/gmail python other_worker.py",
    ]
    if include_worker_1:
        rows.append("  901     1 python mock_services/gmail/server.py --port 9101")
    if include_worker_2:
        rows.append("  902     1 uvicorn mock_services.gmail.server:app --port 9102")
    return rows


def test_scan_excludes_mcp_bridges_tools_pid1_self_and_multi_hop_ancestors(
    check_env_mod: ModuleType,
) -> None:
    res = _ps_result("  PID  PPID COMMAND", _mixed_process_rows())
    with (
        patch.object(check_env_mod.subprocess, "run", return_value=res),
        patch.object(check_env_mod.os, "getpid", return_value=700),
    ):
        found, err = check_env_mod._scan_mock_processes()
        issues = check_env_mod.check_processes()

    assert err is None
    assert [pid for pid, _ in found] == [901, 902]
    assert len(issues) == 2
    assert "pid=901:" in issues[0] and "pid=902:" in issues[1]


def test_scan_handles_cyclic_ppid_ancestry_without_hanging(
    check_env_mod: ModuleType,
) -> None:
    res = _ps_result(
        "  PID  PPID COMMAND",
        [
            "  500   600 sh -c 'echo /opt/mock_services/gmail/server.py && run'",
            "  600   500 bash -c 'echo /opt/mock_services/gmail/server.py && run'",
            "  700   600 python scripts/check_openclaw_env.py",
            "  910     1 python -m mock_services.contacts.server",
        ],
    )
    with (
        patch.object(check_env_mod.subprocess, "run", return_value=res),
        patch.object(check_env_mod.os, "getpid", return_value=700),
    ):
        found, err = check_env_mod._scan_mock_processes()

    assert err is None
    assert [pid for pid, _ in found] == [910]


def test_fix_processes_signals_only_matched_workers_never_excluded_or_ancestors(
    check_env_mod: ModuleType,
) -> None:
    snapshots = [
        _ps_result("  PID  PPID COMMAND", _mixed_process_rows(include_worker_1=True, include_worker_2=True)),
        _ps_result("  PID  PPID COMMAND", _mixed_process_rows(include_worker_1=False, include_worker_2=True)),
        _ps_result("  PID  PPID COMMAND", _mixed_process_rows(include_worker_1=False, include_worker_2=False)),
    ]
    kill_calls: list[tuple[int, int]] = []
    with (
        patch.object(check_env_mod.subprocess, "run", side_effect=snapshots),
        patch.object(check_env_mod.os, "getpid", return_value=700),
        patch.object(check_env_mod.os, "kill", side_effect=lambda p, s: kill_calls.append((p, s))),
        patch.object(check_env_mod.time, "sleep"),
    ):
        actions = check_env_mod._fix_processes()

    sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
    assert kill_calls == [
        (901, signal.SIGTERM),
        (902, signal.SIGTERM),
        (902, sigkill),
    ]
    excluded = {1, 500, 600, 700, 801, 802, 803, 804, 805, 806, 807, 808, 809}
    assert all(pid not in excluded for pid, _ in kill_calls)
    assert any("terminated pid=901:" in a for a in actions)
    assert any("killed pid=902:" in a for a in actions)

@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ("python3 -c 'import time; time.sleep(120)' mock_services/data.json", False),
        ("python report.py mock_services/data.json", False),
        ("bash -c 'grep x /opt/mock_services/a.py'", False),
        ("python scripts/check_openclaw_env.py --config /tmp/mock_services/openclaw.json", False),
        ("python mock_services/gmail/server.py --port 9101", True),
        ("env FOO=1 python3 mock_services/gmail/server.py --port 9102", True),
        ("python -m mock_services.gmail.server --port 9103", True),
        ("uvicorn mock_services.slack.server:app --port 9105", True),
        (
            "python src/ce_runner/_service_exec.py python mock_services/gmail/server.py --port 9106",
            True,
        ),
    ],
)
def test_mock_service_classifier_inspects_only_invocation_target(
    check_env_mod: ModuleType, args: str, expected: bool
) -> None:
    assert check_env_mod._is_mock_service_args(args) is expected


def test_scan_spares_processes_that_only_mention_mock_services_as_arguments(
    check_env_mod: ModuleType,
) -> None:
    res = _ps_result(
        "  PID  PPID COMMAND",
        [
            " 2301     1 python3 -c 'import time; time.sleep(120)' mock_services/data.json",
            " 2302     1 python report.py mock_services/data.json",
            " 2303     1 bash -c 'grep x /opt/mock_services/a.py'",
            " 2304     1 python mock_services/gmail/server.py --port 9101",
        ],
    )
    with (
        patch.object(check_env_mod.subprocess, "run", return_value=res),
        patch.object(check_env_mod.os, "getpid", return_value=99999),
    ):
        found, err = check_env_mod._scan_mock_processes()
    assert err is None
    assert [pid for pid, _ in found] == [2304]
