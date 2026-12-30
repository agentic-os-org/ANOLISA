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
import subprocess
import sys
from pathlib import Path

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
