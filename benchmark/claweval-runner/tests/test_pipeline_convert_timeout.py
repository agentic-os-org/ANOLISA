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

"""Unit tests for phase_convert() subprocess timeout handling."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

from ce_runner import pipeline


def test_phase_convert_passes_default_timeout(tmp_path: Path) -> None:
    session = tmp_path / "session.jsonl"
    task_yaml = tmp_path / "task.yaml"
    out = tmp_path / "trace.jsonl"
    session.write_text("{}\n", encoding="utf-8")
    task_yaml.write_text("task_id: T001\n", encoding="utf-8")

    captured: dict[str, object] = {}

    def fake_run(cmd, **kwargs):
        captured["timeout"] = kwargs.get("timeout")
        out.write_text("{}\n", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with patch.object(pipeline.subprocess, "run", side_effect=fake_run):
        ok = pipeline.phase_convert(str(session), str(task_yaml), str(out))

    assert ok is True
    assert captured["timeout"] == pipeline._CONVERT_TIMEOUT


def test_phase_convert_returns_false_on_timeout(tmp_path: Path) -> None:
    session = tmp_path / "session.jsonl"
    task_yaml = tmp_path / "task.yaml"
    out = tmp_path / "trace.jsonl"
    session.write_text("{}\n", encoding="utf-8")
    task_yaml.write_text("task_id: T001\n", encoding="utf-8")

    def fake_run(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs["timeout"])

    with patch.object(pipeline.subprocess, "run", side_effect=fake_run):
        ok = pipeline.phase_convert(str(session), str(task_yaml), str(out), timeout=5)

    assert ok is False
