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

"""Regression tests for clean CLI I/O error handling in summarize_results.py."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "summarize_results.py"


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )


def _write_valid_batch(path: Path) -> Path:
    path.write_text(
        json.dumps([{"task_id": "T001", "trials": [{"passed": True}]}]),
        encoding="utf-8",
    )
    return path


def test_missing_and_directory_input_exit_cleanly_without_traceback(tmp_path: Path) -> None:
    missing = tmp_path / "missing.json"
    for target in (missing, tmp_path):
        res = _run("--input", str(target))
        assert res.returncode == 1
        assert "Traceback" not in res.stderr
        assert "Error: batch_results.json:" in res.stderr


@pytest.mark.parametrize("flag", ["--input", "--config", "--output"])
@pytest.mark.parametrize("blank", ["", "   "])
def test_blank_path_flags_exit_cleanly_without_traceback(
    tmp_path: Path, flag: str, blank: str
) -> None:
    batch = _write_valid_batch(tmp_path / "batch.json")
    args = [flag, blank] if flag != "--output" else ["--input", str(batch), flag, blank]
    res = _run(*args)
    assert res.returncode == 1
    assert "Traceback" not in res.stderr
    assert f"{flag} must not be empty" in res.stderr


def test_invalid_output_paths_exit_cleanly_without_traceback(tmp_path: Path) -> None:
    batch = _write_valid_batch(tmp_path / "batch.json")
    broken_link = tmp_path / "dangling.csv"
    broken_link.symlink_to(tmp_path / "nonexistent_target.csv")

    for bad_out in (
        tmp_path / "missing_parent" / "out.csv",
        tmp_path,
        broken_link,
    ):
        res = _run("--input", str(batch), "--format", "csv", "--output", str(bad_out))
        assert res.returncode == 1
        assert "Traceback" not in res.stderr
        assert "Error:" in res.stderr
