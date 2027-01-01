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

import os
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "run_integration_test.py"


def _run(args: list[str], *, encoding: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = encoding
    env["PYTHONUTF8"] = "0"
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=SCRIPT.parent.parent,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=30,
        check=False,
    )


def test_integration_banner_survives_gbk_stdout() -> None:
    result = _run(["--range", "abc"], encoding="gbk")
    stdout = result.stdout.decode("gbk", errors="replace")
    stderr = result.stderr.decode("gbk", errors="replace")
    assert result.returncode in (1, 2)
    assert "UnicodeEncodeError" not in stderr
    assert "一键完整集成测试" in stdout


def test_integration_help_survives_gbk_stdout() -> None:
    result = _run(["--help"], encoding="gbk")
    stdout = result.stdout.decode("gbk", errors="replace")
    stderr = result.stderr.decode("gbk", errors="replace")
    assert result.returncode == 0
    assert "UnicodeEncodeError" not in stderr
    assert "usage:" in stdout
