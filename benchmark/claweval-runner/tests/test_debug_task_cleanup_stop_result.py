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

"""Unit tests for stop_container return value checking in debug_task cleanup."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from unittest.mock import MagicMock

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "debug_task.py"


def _load_mod():
    spec = importlib.util.spec_from_file_location("debug_task_cleanup_mod", SCRIPT_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def test_cleanup_debug_resources_warns_when_stop_container_returns_false(capsys) -> None:
    mod = _load_mod()
    runner = MagicMock()
    runner.stop_container.return_value = False
    mod._cleanup_debug_resources({"runner": runner, "handle": "h1"})
    out = capsys.readouterr().out
    assert "[warn] stop_container" in out
    assert "Container: stopped" not in out


def test_cleanup_debug_resources_logs_stopped_when_stop_container_returns_true(capsys) -> None:
    mod = _load_mod()
    runner = MagicMock()
    runner.stop_container.return_value = True
    mod._cleanup_debug_resources({"runner": runner, "handle": "h1"})
    out = capsys.readouterr().out
    assert "Container: stopped" in out
    assert "[warn] stop_container" not in out
