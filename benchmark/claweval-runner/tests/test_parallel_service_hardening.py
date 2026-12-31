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

"""Regression tests for parallel mock service validation and loopback isolation."""

from __future__ import annotations

import os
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


def _base_service(**overrides: object) -> dict[str, object]:
    svc: dict[str, object] = {
        "name": "svc",
        "port": 9100,
        "command": "python server.py",
    }
    svc.update(overrides)
    return svc


@pytest.mark.parametrize("bad_name", [None, "", "   ", 123])
def test_start_rejects_missing_or_blank_service_name(
    tmp_path: Path, bad_name: object
) -> None:
    svc = _base_service()
    if bad_name is None:
        svc.pop("name")
    else:
        svc["name"] = bad_name
    path = _write_task(tmp_path, [svc])
    with pytest.raises(ValueError, match="non-empty string 'name'"):
        parallel.start_mock_services_with_offset(str(path), str(path.parent), 0)


@pytest.mark.parametrize(
    ("raw_port", "offset", "match"),
    [
        (True, 50, "integer 'port'"),
        (False, 50, "integer 'port'"),
        ("9100", 0, "integer 'port'"),
        (65530, 50, "outside 1..65535"),
        (0, 0, "outside 1..65535"),
        (10, -20, "port_offset must be non-negative"),
    ],
)
def test_start_rejects_invalid_or_overflowing_port(
    tmp_path: Path, raw_port: object, offset: int, match: str
) -> None:
    path = _write_task(tmp_path, [_base_service(port=raw_port)])
    with pytest.raises(ValueError, match=match):
        parallel.start_mock_services_with_offset(str(path), str(path.parent), offset)


@pytest.mark.parametrize("bad_command", [None, "", []])
def test_start_rejects_missing_or_empty_command(
    tmp_path: Path, bad_command: object
) -> None:
    svc = _base_service()
    if bad_command is None:
        svc.pop("command")
    else:
        svc["command"] = bad_command
    path = _write_task(tmp_path, [svc])
    with pytest.raises(ValueError, match="command"):
        parallel.start_mock_services_with_offset(str(path), str(path.parent), 0)


@pytest.mark.parametrize("bad_env", [["a", "b"], "KEY=VAL", 42])
def test_start_rejects_nonmapping_env(tmp_path: Path, bad_env: object) -> None:
    path = _write_task(tmp_path, [_base_service(env=bad_env)])
    with pytest.raises(ValueError, match="env must be a mapping"):
        parallel.start_mock_services_with_offset(str(path), str(path.parent), 0)


def test_start_rejects_env_tasks_path_traversal(tmp_path: Path) -> None:
    path = _write_task(tmp_path, [_base_service(env={"DATA": "tasks/../../etc/passwd"})])
    with patch("subprocess.Popen") as popen:
        with pytest.raises(ValueError, match="escapes tasks directory"):
            parallel.start_mock_services_with_offset(str(path), str(path.parent), 0)
    popen.assert_not_called()


def test_workers_keep_distinct_ports_with_an_explicit_service_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PORT", "8000")
    path = _write_task(tmp_path, [_base_service(env={"PORT": "9100", "MODE": "test"})])
    with patch("subprocess.Popen") as popen:
        popen.return_value.poll.return_value = None
        for offset in (0, parallel.PORT_STRIDE, 2 * parallel.PORT_STRIDE):
            parallel.start_mock_services_with_offset(str(path), str(path.parent), offset)

    environments = [call.kwargs["env"] for call in popen.call_args_list]
    assert [env["PORT"] for env in environments] == [
        str(9100 + slot * parallel.PORT_STRIDE) for slot in range(3)
    ]
    assert all(env["MODE"] == "test" for env in environments)
    assert os.environ["PORT"] == "8000"


def test_start_resolves_contained_env_tasks_path(tmp_path: Path) -> None:
    data_dir = tmp_path / "tasks" / "T001" / "data"
    data_dir.mkdir(parents=True)
    path = _write_task(tmp_path, [_base_service(env={"DATA": "tasks/T001/data"})])
    proc = MagicMock()
    proc.poll.return_value = None
    with patch("subprocess.Popen", return_value=proc) as popen:
        parallel.start_mock_services_with_offset(str(path), str(path.parent), 50)
    env = popen.call_args.kwargs["env"]
    assert env["PORT"] == "9150"
    assert Path(env["DATA"]).resolve() == data_dir.resolve()


@pytest.mark.parametrize(
    "bad_timeout",
    ["10", False, True, -1, float("nan"), float("inf")],
)
def test_start_rejects_invalid_ready_timeout_and_terminates_process(
    tmp_path: Path, bad_timeout: object
) -> None:
    path = _write_task(
        tmp_path,
        [
            _base_service(
                health_check="http://127.0.0.1:9100/health",
                ready_timeout=bad_timeout,
            )
        ],
    )
    proc = MagicMock()
    proc.poll.return_value = 1
    with (
        patch("ce_runner.parallel._probe_health", side_effect=ConnectionError("down")),
        patch("subprocess.Popen", return_value=proc),
    ):
        with pytest.raises(ValueError, match="ready_timeout"):
            parallel.start_mock_services_with_offset(str(path), str(path.parent), 0)
    proc.terminate.assert_called_once_with()


def test_start_allows_zero_ready_timeout(tmp_path: Path) -> None:
    path = _write_task(
        tmp_path,
        [
            _base_service(
                health_check="http://127.0.0.1:9100/health",
                ready_timeout=0,
            )
        ],
    )
    proc = MagicMock()
    proc.poll.return_value = None
    with (
        patch("ce_runner.parallel._probe_health", side_effect=ConnectionError("down")),
        patch("subprocess.Popen", return_value=proc),
    ):
        with pytest.raises(RuntimeError, match="within 0s"):
            parallel.start_mock_services_with_offset(str(path), str(path.parent), 0)


def test_reset_validates_name_and_disables_env_proxy(tmp_path: Path) -> None:
    missing_name = _write_task(tmp_path, [{"reset_endpoint": "http://127.0.0.1:9100/reset"}])
    with pytest.raises(ValueError, match="non-empty string 'name'"):
        parallel.reset_services_with_offset(str(missing_name), 0)

    good = _write_task(
        tmp_path,
        [{"name": "svc", "reset_endpoint": "http://127.0.0.1:9100/reset"}],
    )
    with patch("httpx.post", return_value=SimpleNamespace(status_code=200)) as post:
        parallel.reset_services_with_offset(str(good), 50)
    assert post.call_args.args[0] == "http://127.0.0.1:9150/reset"
    assert post.call_args.kwargs["trust_env"] is False
