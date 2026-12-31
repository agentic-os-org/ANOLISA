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

"""Process-tree cleanup tests for check_openclaw_env.py --fix."""

from __future__ import annotations

import importlib.util
import signal
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import pytest

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "check_openclaw_env.py"
_NESTED_SERVICE_EXEC = (
    "python3 -m ce_runner._service_exec python3 -m ce_runner._service_exec "
    "python3 -m ce_runner._service_exec python3 -m ce_runner._service_exec "
    "python3 mock_services/gmail/server.py"
)


@pytest.fixture(scope="module")
def check_env_mod() -> ModuleType:
    spec = importlib.util.spec_from_file_location("ce_check_env_process_tree", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["ce_check_env_process_tree"] = mod
    spec.loader.exec_module(mod)
    return mod


def _ps_result(rows: list[str]) -> SimpleNamespace:
    return SimpleNamespace(returncode=0, stdout="\n".join(["  PID  PPID ARGS", *rows]) + "\n", stderr="")


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ("python3 -m ce_runner._service_exec python3 mock_services/gmail/server.py --port 9107", True),
        ("python -m ce_runner._service_exec python -m uvicorn mock_services.slack:app", True),
        ("python3 -um ce_runner._service_exec python3 mock_services/gmail/server.py", True),
        ("env PYTHONPATH=src python3 -m ce_runner._service_exec python3 mock_services/a.py", True),
        ("python3 -m ce_runner._service_exec python3 -c 'import mock_services'", False),
        ("python3 -m ce_runner._service_exec", False),
        (_NESTED_SERVICE_EXEC, False),
    ],
)
def test_mock_service_classifier_unwraps_service_exec_module(
    check_env_mod: ModuleType, args: str, expected: bool
) -> None:
    assert check_env_mod._is_mock_service_args(args) is expected


def test_fix_processes_reaps_descendants_of_matched_workers(check_env_mod: ModuleType) -> None:
    base = [
        "    1     0 /sbin/init",
        "  500   499 bash -c 'run mock_services/w.sh'",
        "  600   500 python scripts/check_openclaw_env.py",
        " 2201     1 uvicorn other_app:app",
    ]
    snapshots = [
        _ps_result([
            *base,
            " 2101   600 python mock_services/gmail/server.py --port 9101",
            " 2102  2101 python -c 'import time; time.sleep(120)'",
            " 2103  2102 sleep 120",
        ]),
        _ps_result([*base, " 2102     1 python -c 'import time; time.sleep(120)'"]),
    ]
    kill_calls: list[tuple[int, int]] = []
    with (
        patch.object(check_env_mod.subprocess, "run", side_effect=snapshots),
        patch.object(check_env_mod.os, "getpid", return_value=600),
        patch.object(check_env_mod.os, "kill", side_effect=lambda p, s: kill_calls.append((p, s))),
        patch.object(check_env_mod.time, "sleep"),
    ):
        actions = check_env_mod._fix_processes()
    sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
    assert kill_calls == [
        (2101, signal.SIGTERM),
        (2102, signal.SIGTERM),
        (2103, signal.SIGTERM),
        (2102, sigkill),
    ]
    assert {1, 499, 500, 600, 2201}.isdisjoint(pid for pid, _ in kill_calls)
    assert any("terminated pid=2101:" in a for a in actions)
    assert any("killed pid=2102:" in a for a in actions)
    assert any("terminated pid=2103:" in a for a in actions)
