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


def test_scan_matches_module_launched_service_exec_and_bounds_nesting(
    check_env_mod: ModuleType,
) -> None:
    res = _ps_result(
        "  PID  PPID ARGS",
        [
            " 3101     1 python3 -m ce_runner._service_exec python3 mock_services/gmail/server.py --port 9107",
            " 3102     1 env FOO=1 python -m ce_runner._service_exec python -m uvicorn mock_services.slack:app --port 9108",
            (
                " 3104     1 python3 -m ce_runner._service_exec python3 -m ce_runner._service_exec "
                "python3 -m ce_runner._service_exec python3 -m ce_runner._service_exec "
                "python3 mock_services/gmail/server.py"
            ),
        ],
    )
    with (
        patch.object(check_env_mod.subprocess, "run", return_value=res),
        patch.object(check_env_mod.os, "getpid", return_value=99999),
    ):
        found, err = check_env_mod._scan_mock_processes()

    assert err is None
    assert [pid for pid, _ in found] == [3101, 3102]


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


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        # Option-bearing uvicorn/gunicorn true positives
        ("uvicorn --host 0.0.0.0 --port 9100 mock_services.gmail:app", True),
        ("uvicorn --port 9150 --log-level warning mock_services.calendar.server:app", True),
        ("uvicorn --host=0.0.0.0 --port=9100 mock_services.gmail:app", True),
        ("uvicorn --reload --port 9100 mock_services.gmail:app", True),
        ("uvicorn -- mock_services.gmail:app", True),
        ("uvicorn --host 0.0.0.0 -- mock_services.gmail:app", True),
        ("gunicorn -w 2 -b 127.0.0.1:9100 mock_services.gmail:app", True),
        ("gunicorn -w2 -b127.0.0.1:9100 --config /etc/g.py mock_services.gmail:app", True),
        ("gunicorn -Dw 2 -b 127.0.0.1:9100 mock_services.gmail:app", True),
        ("gunicorn --bind=127.0.0.1:9100 -- mock_services.gmail:app", True),
        # python -m uvicorn / gunicorn (direct, env-wrapped, _service_exec, clustered flags)
        ("python3 -m uvicorn mock_services.gmail.server:app --port 9100", True),
        ("python3 -m uvicorn --host 127.0.0.1 --port 9100 mock_services.gmail.server:app", True),
        ("python3 -um uvicorn --port 9100 mock_services.gmail.server:app", True),
        ("python3 -m uvicorn.main --port 9100 mock_services.gmail.server:app", True),
        (
            "python3 src/ce_runner/_service_exec.py python3 -m uvicorn --port 9100 "
            "mock_services.gmail.server:app",
            True,
        ),
        ("python3 -m gunicorn -w 2 -b 127.0.0.1:9100 mock_services.gmail.server:app", True),
        (
            "python3 -m gunicorn.app.wsgiapp -w 2 -b 127.0.0.1:9100 "
            "mock_services.gmail.server:app",
            True,
        ),
        ("env PORT=9150 python3 -m uvicorn --port 9150 mock_services.slack.server:app", True),
        # Shell and Python value-taking flags
        ("sh -o errexit mock_services/run.sh", True),
        ("sh -euo pipefail mock_services/run.sh", True),
        ("bash +o noglob -- mock_services/run.sh", True),
        ("bash -O extglob mock_services/run.sh", True),
        ("sh mock_services/run.sh -c /etc/app.conf", True),
        ("python3 --check-hash-based-pycs always mock_services/gmail/server.py", True),
        ("python3 --check-hash-based-pycs=always mock_services/gmail/server.py", True),
        ("python3 -Wignore::ResourceWarning mock_services/gmail/server.py", True),
        # False-positive safety: option values mentioning mock_services must NEVER match
        ("uvicorn --log-config /tmp/mock_services.ini other_app:app", False),
        ("uvicorn --log-config=/tmp/mock_services.ini other_app:app", False),
        ("uvicorn --app-dir /tmp/mock_services other_app:app", False),
        ("uvicorn --log-config /tmp/mock_services.ini", False),
        ("gunicorn --chdir /tmp/mock_services other_app:app", False),
        ("gunicorn --access-logfile /var/log/mock_services.log other_app:app", False),
        ("gunicorn -c /tmp/mock_services/gunicorn.conf.py other_app:app", False),
        ("gunicorn -c/tmp/mock_services/gunicorn.conf.py other_app:app", False),
        ("gunicorn -b unix:/tmp/mock_services.sock other_app:app", False),
        ("gunicorn -n mock_services.proxy other_app:app", False),
        ("python3 -m uvicorn --env-file mock_services/.env other_app:app", False),
        ("python3 -m gunicorn --chdir /tmp/mock_services other_app:app", False),
        (
            "python3 src/ce_runner/_service_exec.py python3 -m uvicorn "
            "--log-config /tmp/mock_services.ini other_app:app",
            False,
        ),
        ("sh -o errexit -c 'python mock_services/gmail/server.py'", False),
        ("bash -lc 'echo /opt/mock_services/a.py'", False),
        ("bash --rcfile /tmp/mock_services/bashrc other_app.sh", False),
        ("sh -s mock_services/run.sh", False),
        ("python3 --check-hash-based-pycs always -c 'mock_services'", False),
        ("python3 --check-hash-based-pycs mock_services/gmail/server.py", False),
        ("python3 -W mock_services/a.py other_app.py", False),
        # Bounded depth for repeated _service_exec.py nesting
        (
            "python3 _service_exec.py python3 _service_exec.py python3 _service_exec.py "
            "python3 -m uvicorn --port 9100 mock_services.gmail:app",
            False,
        ),
    ],
)
def test_mock_service_classifier_parses_asgi_wsgi_python_module_and_shell_flags(
    check_env_mod: ModuleType, args: str, expected: bool
) -> None:
    assert check_env_mod._is_mock_service_args(args) is expected


def test_extract_asgi_wsgi_target_direct_edge_cases(check_env_mod: ModuleType) -> None:
    extract = check_env_mod._extract_asgi_wsgi_target
    assert extract("uvicorn", ["--host", "0.0.0.0", "--port", "9100", "mock_services.gmail:app"]) == (
        "mock_services.gmail:app"
    )
    assert extract("uvicorn", ["--log-config", "/tmp/mock_services.ini", "other_app:app"]) == (
        "other_app:app"
    )
    assert extract("uvicorn", ["--log-config", "/tmp/mock_services.ini"]) is None
    assert extract("uvicorn", ["--"]) is None
    assert extract("uvicorn", ["--", "mock_services.gmail:app"]) == "mock_services.gmail:app"
    assert extract("gunicorn", ["-w2", "-b127.0.0.1:9100", "--config", "/etc/g.py", "mock_services.gmail:app"]) == (
        "mock_services.gmail:app"
    )
    assert extract("gunicorn", ["-Dc/tmp/mock_services.py", "other_app:app"]) == "other_app:app"
    assert extract("gunicorn", ["-Dw", "2", "mock_services.gmail:app"]) == "mock_services.gmail:app"


def test_fix_processes_handles_option_bearing_workers_and_spares_unrelated_apps(
    check_env_mod: ModuleType,
) -> None:
    unrelated_rows = [
        " 1101     1 uvicorn --log-config /tmp/mock_services.ini other_app:app",
        " 1102     1 gunicorn --chdir /tmp/mock_services other_app:app",
        " 1103     1 gunicorn --access-logfile /var/log/mock_services.log other_app:app",
        " 1104     1 python3 -m uvicorn --env-file mock_services/.env other_app:app",
        " 1105     1 sh -o errexit -c 'python mock_services/gmail/server.py'",
        " 1106     1 python3 --check-hash-based-pycs always -c 'mock_services'",
    ]
    worker_rows = [
        " 1201     1 uvicorn --host 0.0.0.0 --port 9100 mock_services.gmail:app",
        " 1202     1 gunicorn -w 2 -b 127.0.0.1:9100 mock_services.gmail:app",
        " 1203     1 python3 -m uvicorn --host 127.0.0.1 --port 9101 mock_services.slack.server:app",
        " 1204     1 python3 src/ce_runner/_service_exec.py python3 -m uvicorn --port 9102 mock_services.gmail.server:app",
        " 1205     1 sh -o errexit mock_services/run.sh",
        " 1206     1 python3 --check-hash-based-pycs always mock_services/gmail/server.py",
    ]
    snapshots = [
        _ps_result("  PID  PPID COMMAND", [*unrelated_rows, *worker_rows]),
        _ps_result("  PID  PPID COMMAND", [*unrelated_rows, worker_rows[1]]),
        _ps_result("  PID  PPID COMMAND", unrelated_rows),
    ]
    kill_calls: list[tuple[int, int]] = []
    with (
        patch.object(check_env_mod.subprocess, "run", side_effect=snapshots),
        patch.object(check_env_mod.os, "getpid", return_value=99999),
        patch.object(check_env_mod.os, "kill", side_effect=lambda p, s: kill_calls.append((p, s))),
        patch.object(check_env_mod.time, "sleep"),
    ):
        actions = check_env_mod._fix_processes()

    sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
    assert kill_calls == [
        (1201, signal.SIGTERM),
        (1202, signal.SIGTERM),
        (1203, signal.SIGTERM),
        (1204, signal.SIGTERM),
        (1205, signal.SIGTERM),
        (1206, signal.SIGTERM),
        (1202, sigkill),
    ]
    spared = {1101, 1102, 1103, 1104, 1105, 1106}
    assert all(pid not in spared for pid, _ in kill_calls)
    assert any("terminated pid=1201:" in a for a in actions)
    assert any("killed pid=1202:" in a for a in actions)
    assert any("terminated pid=1203:" in a for a in actions)
    assert any("terminated pid=1204:" in a for a in actions)
    assert any("terminated pid=1205:" in a for a in actions)
    assert any("terminated pid=1206:" in a for a in actions)
