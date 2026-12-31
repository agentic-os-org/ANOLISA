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

"""CLI option abbreviations must be rejected instead of silently accepted."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

RUNNER_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = RUNNER_DIR / "scripts"

CASES = [
    ("debug_task.py", ["--conf", "x"], ["--config", "x"]),
    ("generate_trial_reports.py", ["--conf", "x"], ["--config", "x"]),
    ("summarize_results.py", ["--conf", "x"], ["--config", "x"]),
    ("prompt_task.py", ["--conf", "x"], ["--config", "x"]),
]


def _run(script: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / script), *args],
        cwd=RUNNER_DIR,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
    )


@pytest.mark.parametrize(("script", "abbrev", "full"), CASES)
def test_abbreviated_option_is_rejected(script: str, abbrev: list[str], full: list[str]) -> None:
    result = _run(script, *abbrev)
    assert result.returncode == 2, result.stdout + result.stderr
    assert "unrecognized arguments" in result.stderr


@pytest.mark.parametrize(("script", "abbrev", "full"), CASES)
def test_full_option_still_reaches_help(script: str, abbrev: list[str], full: list[str]) -> None:
    result = _run(script, *full, "--help")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "usage:" in result.stdout.lower()
