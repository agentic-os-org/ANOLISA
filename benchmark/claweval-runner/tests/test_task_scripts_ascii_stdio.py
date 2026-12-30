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

"""ASCII/GBK console regression tests for task helper scripts."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

RUNNER = Path(__file__).resolve().parents[1]
SCRIPTS = RUNNER / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(RUNNER / "src"))


def _load(name: str, filename: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_configure_stdio_safe_sets_replace_on_both_streams() -> None:
    module = _load("run_task_compare_stdio", "run_task_compare.py")

    class Stream:
        encoding = "ascii"
        errors = "strict"

        def reconfigure(self, **kwargs):
            self.errors = kwargs["errors"]

    stdout, stderr = Stream(), Stream()
    original = sys.stdout, sys.stderr
    try:
        sys.stdout, sys.stderr = stdout, stderr
        module._configure_stdio_safe()
    finally:
        sys.stdout, sys.stderr = original
    assert stdout.errors == "replace"
    assert stderr.errors == "replace"


def test_status_markers_fall_back_to_ascii_labels() -> None:
    module = _load("run_task_compare_markers", "run_task_compare.py")

    class AsciiStream:
        encoding = "ascii"

    original = sys.stdout
    try:
        sys.stdout = AsciiStream()
        assert module._status_marker(True) == "OK"
        assert module._status_marker(False) == "FAIL"
    finally:
        sys.stdout = original

    class Utf8Stream:
        encoding = "utf-8"

    try:
        sys.stdout = Utf8Stream()
        assert module._status_marker(True) == "✅"
        assert module._status_marker(False) == "❌"
    finally:
        sys.stdout = original


def test_prompt_task_survives_ascii_model_output() -> None:
    code = (
        "import importlib.util, sys\n"
        "spec = importlib.util.spec_from_file_location('p', sys.argv[1])\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        "mod._configure_stdio_safe()\n"
        "print('中文回复 ✅')\n"
    )
    env = {**os.environ, "PYTHONIOENCODING": "ascii", "PYTHONUTF8": "0"}
    result = subprocess.run(
        [sys.executable, "-B", "-c", code, str(SCRIPTS / "prompt_task.py")],
        cwd=RUNNER,
        env=env,
        capture_output=True,
        text=True,
        encoding="ascii",
        errors="replace",
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert "?" in result.stdout
    assert "Traceback" not in result.stderr
