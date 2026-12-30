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

"""Readiness handling of start_mock_services_with_offset."""

from __future__ import annotations

import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from ce_runner import parallel


def _write_task(tmp_path, ready_timeout: int) -> str:
    task_yaml = tmp_path / "task.yaml"
    task_yaml.write_text(
        "services:\n"
        "  - name: judge-mock\n"
        "    port: 8010\n"
        "    command: python -m http.server 8010\n"
        "    health_check: http://localhost:8010/healthz\n"
        "    health_check_method: GET\n"
        f"    ready_timeout: {ready_timeout}\n"
    )
    return str(task_yaml)


def test_unready_service_raises_instead_of_continuing(tmp_path, monkeypatch) -> None:
    task_yaml = _write_task(tmp_path, 0)
    response = MagicMock(status_code=503)
    monkeypatch.setattr(parallel.httpx, "get", lambda *a, **k: response)
    monkeypatch.setattr(parallel.subprocess, "Popen", MagicMock())
    with pytest.raises(RuntimeError, match="judge-mock"):
        parallel.start_mock_services_with_offset(task_yaml, str(tmp_path), 0)


def test_ready_service_short_circuits_without_spawn(tmp_path, monkeypatch) -> None:
    task_yaml = _write_task(tmp_path, 15)
    response = MagicMock(status_code=200)
    monkeypatch.setattr(parallel.httpx, "get", lambda *a, **k: response)
    popen = MagicMock()
    monkeypatch.setattr(parallel.subprocess, "Popen", popen)
    parallel.start_mock_services_with_offset(task_yaml, str(tmp_path), 0)
    popen.assert_not_called()


def test_windows_readiness_reports_the_service_exit_code(tmp_path, monkeypatch) -> None:
    """Exercise the Windows launch path without depending on the host's POSIX limits."""
    monkeypatch.setattr(parallel, "os", SimpleNamespace(name="nt", environ=os.environ, path=os.path))
    popen = MagicMock(wraps=parallel.subprocess.Popen)
    monkeypatch.setattr(parallel.subprocess, "Popen", popen)
    task_dir = tmp_path / "tasks" / "probe"
    task_dir.mkdir(parents=True)
    (tmp_path / "probe.py").write_text("raise SystemExit(23)\n", encoding="utf-8")
    task_yaml = task_dir / "task.yaml"
    service = {
        "name": "probe",
        "port": 8010,
        "command": [sys.executable, "probe.py"],
        "health_check": "http://localhost:8010/healthz",
        "ready_timeout": 5,
    }
    task_yaml.write_text(json.dumps({"services": [service]}), encoding="utf-8")
    monkeypatch.setattr(parallel, "_probe_health", MagicMock(return_value=MagicMock(status_code=503)))

    with pytest.raises(RuntimeError, match="process exited prematurely with code 23"):
        parallel.start_mock_services_with_offset(str(task_yaml), str(task_dir), 0)
    assert popen.call_args.args[0] == service["command"]


def test_spawn_applies_address_space_limit_without_preexec_callback(tmp_path, monkeypatch):
    pytest.importorskip("resource", reason="RLIMIT_AS is a POSIX resource limit")
    task_dir = tmp_path / "tasks" / "probe"
    task_dir.mkdir(parents=True)
    probe = tmp_path / "probe.py"
    limit_file = tmp_path / "limit.txt"
    probe.write_text(
        "from pathlib import Path\n"
        "import resource\n"
        "import sys\n"
        "soft, hard = resource.getrlimit(resource.RLIMIT_AS)\n"
        "Path(sys.argv[1]).write_text(f'{soft} {hard}')\n"
    )
    task_yaml = task_dir / "task.yaml"
    task_yaml.write_text(
        "services:\n"
        "  - name: limit-probe\n"
        "    port: 8010\n"
        f"    command: {sys.executable} {probe} {limit_file}\n"
        "    health_check: http://localhost:8010/healthz\n"
        "    health_check_method: GET\n"
    )

    real_popen = parallel.subprocess.Popen

    def spawn(*args, **kwargs):
        assert "preexec_fn" not in kwargs
        child = real_popen(*args, **kwargs)
        assert child.wait(timeout=10) == 0
        return child

    monkeypatch.setattr(parallel.subprocess, "Popen", spawn)
    monkeypatch.setattr(
        parallel.httpx, "get",
        lambda *args, **kwargs: MagicMock(status_code=200 if limit_file.exists() else 503),
    )
    parallel.start_mock_services_with_offset(str(task_yaml), str(task_dir), 0)

    limit = 512 * 1024 * 1024
    assert limit_file.read_text() == f"{limit} {limit}"
