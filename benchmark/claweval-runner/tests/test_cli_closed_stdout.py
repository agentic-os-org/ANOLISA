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

"""Closed stdout must report a write failure and exit 1 for ClawEval CLIs."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"

pytestmark = pytest.mark.skipif(
    os.name == "nt", reason="closed pipe write semantics differ on Windows"
)


def _run_closed_stdout(script: str, *args: str, share_stderr: bool = False, env=None):
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    try:
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPTS / script), *args],
            stdin=subprocess.DEVNULL,
            stdout=write_fd,
            stderr=write_fd if share_stderr else subprocess.PIPE,
            text=True,
            timeout=60,
            env=env,
        )
    finally:
        os.close(write_fd)


def _assert_reported(result: subprocess.CompletedProcess[str], expected: str) -> None:
    assert result.returncode == 1, result.stderr
    assert "error: cannot write " + expected in result.stderr
    assert "Traceback" not in result.stderr
    assert "Exception ignored" not in result.stderr


def _make_tasks(tmp_path: Path) -> Path:
    tasks = tmp_path / "tasks"
    for name in ("T001", "M001"):
        directory = tasks / name
        directory.mkdir(parents=True)
        (directory / "task.yaml").write_text(f"task_id: {name}\ndifficulty: easy\n", encoding="utf-8")
    return tasks


def _write_batches(tmp_path: Path) -> tuple[Path, Path]:
    baseline = tmp_path / "baseline.json"
    candidate = tmp_path / "candidate.json"
    for path, passed in ((baseline, True), (candidate, False)):
        record = [{"task_id": "T001", "avg_passed": passed, "avg_score": float(passed)}]
        path.write_text(json.dumps(record), encoding="utf-8")
    return baseline, candidate


@pytest.mark.parametrize(
    ("script", "expected"),
    [
        ("list_tasks.py", "task listing"),
        ("task_index_map.py", "task index map"),
        ("compare_batch_results.py", "batch comparison output"),
        ("configure_model.py", "model configuration summary"),
        ("run_task_compare.py", "task comparison output"),
        ("check_openclaw_env.py", "openclaw environment report"),
    ],
)
def test_help_write_failure_exits_one(script: str, expected: str) -> None:
    _assert_reported(_run_closed_stdout(script, "--help"), expected)


def test_list_tasks_names_write_failure_exits_one(tmp_path: Path) -> None:
    result = _run_closed_stdout(
        "list_tasks.py", "--tasks-dir", str(_make_tasks(tmp_path)), "--format", "names"
    )
    _assert_reported(result, "task listing")


def test_task_index_map_write_failure_exits_one(tmp_path: Path) -> None:
    result = _run_closed_stdout(
        "task_index_map.py", "--tasks-dir", str(_make_tasks(tmp_path))
    )
    _assert_reported(result, "task index map")


def test_compare_batch_results_write_failure_exits_one(tmp_path: Path) -> None:
    baseline, candidate = _write_batches(tmp_path)
    result = _run_closed_stdout(
        "compare_batch_results.py",
        "--baseline",
        str(baseline),
        "--candidate",
        str(candidate),
    )
    _assert_reported(result, "batch comparison output")


def test_compare_batch_results_keeps_input_error_exit_code(tmp_path: Path) -> None:
    _, candidate = _write_batches(tmp_path)
    result = _run_closed_stdout(
        "compare_batch_results.py",
        "--baseline",
        str(tmp_path / "missing.json"),
        "--candidate",
        str(candidate),
    )
    assert result.returncode == 1, result.stderr
    assert "Cannot compare batches:" in result.stderr
    assert "cannot write" not in result.stderr


def test_configure_model_write_failure_exits_one(tmp_path: Path) -> None:
    config_dir = tmp_path / "claw-eval"
    config_dir.mkdir()
    (config_dir / "config.yaml").write_text("model: {model_id: old}\n", encoding="utf-8")
    result = _run_closed_stdout(
        "configure_model.py",
        "--config-dir",
        str(config_dir),
        "--api-key",
        "fixture",
        "--model-id",
        "updated",
    )
    _assert_reported(result, "model configuration summary")


def test_configure_model_interactive_abort_flushes_closed_stdout(tmp_path: Path) -> None:
    config_dir = tmp_path / "claw-eval"
    config_dir.mkdir()
    result = _run_closed_stdout("configure_model.py", "--config-dir", str(config_dir))
    _assert_reported(result, "model configuration summary")


def test_both_stdout_and_stderr_closed_pipe_exits_one() -> None:
    result = _run_closed_stdout("list_tasks.py", "--help", share_stderr=True)
    assert result.returncode == 1, result.stderr


def test_check_openclaw_env_report_write_failure_exits_one(tmp_path: Path) -> None:
    env = {**os.environ, "PATH": ""}
    result = _run_closed_stdout(
        "check_openclaw_env.py", "--config", str(tmp_path / "openclaw.json"), env=env
    )
    _assert_reported(result, "openclaw environment report")


@pytest.mark.parametrize("script", ["compare_batch_results.py", "run_task_compare.py"])
def test_argument_error_keeps_exit_two(script: str) -> None:
    result = _run_closed_stdout(script, "--bogus")
    assert result.returncode == 2, result.stderr
    assert "usage:" in result.stderr
    assert "cannot write" not in result.stderr
