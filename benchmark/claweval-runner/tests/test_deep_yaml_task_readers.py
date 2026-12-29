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

"""Regression tests for deeply nested task YAML readers."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

RUNNER_ROOT = Path(__file__).resolve().parents[1]
SRC = RUNNER_ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

DEEP_DEPTH = max(5000, sys.getrecursionlimit() * 2 + 100)


def _deep_yaml(depth: int = DEEP_DEPTH) -> str:
    return "nested: " + "[" * depth + "]" * depth + "\n"


def test_mock_service_manager_deep_task_yaml_raises_value_error(tmp_path: Path) -> None:
    from ce_runner.mcp_mock_services import MockServiceManager

    task = tmp_path / "tasks" / "T1" / "task.yaml"
    task.parent.mkdir(parents=True)
    task.write_text(_deep_yaml(), encoding="utf-8")

    with pytest.raises(ValueError, match="YAML nesting is too deep"):
        MockServiceManager(task)


def test_sandbox_task_id_deep_yaml_raises_value_error(tmp_path: Path) -> None:
    from ce_runner.mcp_sandbox_tools import _resolve_sandbox_task_id

    task = tmp_path / "task.yaml"
    task.write_text(_deep_yaml(), encoding="utf-8")

    with pytest.raises(ValueError, match="YAML nesting is too deep"):
        _resolve_sandbox_task_id(task)


def test_session_trace_converter_load_task_yaml_maps_recursion_error(
    tmp_path: Path,
) -> None:
    from ce_runner.session_trace_converter import load_task_yaml

    task = tmp_path / "task.yaml"
    task.write_text(_deep_yaml(), encoding="utf-8")

    with pytest.raises(ValueError, match="YAML nesting is too deep"):
        load_task_yaml(task)


def test_session_trace_converter_cli_reports_deep_task_yaml(tmp_path: Path) -> None:
    session = tmp_path / "session.jsonl"
    session.write_text("", encoding="utf-8")
    task = tmp_path / "task.yaml"
    task.write_text(_deep_yaml(), encoding="utf-8")
    output = tmp_path / "trace.jsonl"

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "ce_runner.session_trace_converter",
            "--session",
            str(session),
            "--task-yaml",
            str(task),
            "--output",
            str(output),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
        env={**os.environ, "PYTHONPATH": str(SRC)},
    )

    assert result.returncode == 2
    assert "YAML nesting is too deep" in result.stderr
    assert "RecursionError" not in result.stderr
    assert "Traceback" not in result.stderr
    assert not output.exists()
