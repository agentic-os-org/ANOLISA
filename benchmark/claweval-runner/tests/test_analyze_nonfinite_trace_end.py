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

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from unittest.mock import patch

import pytest


def test_generate_reports_sanitizes_nonfinite_trace_end_metrics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    spec = importlib.util.spec_from_file_location("analyze_nonfinite", scripts / "analyze.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    tasks_dir = tmp_path / "tasks"
    task_dir = tasks_dir / "T001"
    task_dir.mkdir(parents=True)
    (task_dir / "task.yaml").write_text("task_id: T001\ntask_name: demo\n", encoding="utf-8")

    trace_dir = tmp_path / "traces"
    trace_dir.mkdir()
    trace_path = trace_dir / "T001_abc.jsonl"
    trace_path.write_text(
        json.dumps({"type": "trace_start", "task_id": "T001", "trace_id": "t1"})
        + "\n"
        + json.dumps(
            {
                "type": "grading_result",
                "task_id": "T001",
                "trace_id": "t1",
                "passed": False,
                "task_score": 0.0,
                "scores": {},
            }
        )
        + "\n"
        + json.dumps(
            {
                "type": "trace_end",
                "task_id": "T001",
                "trace_id": "t1",
                "total_turns": float("inf"),
                "wall_time_s": float("nan"),
            }
        )
        + "\n",
        encoding="utf-8",
    )
    report_dir = tmp_path / "reports"

    with patch.object(mod, "llm_classify_failure", return_value={"category": "other"}):
        mod.generate_reports(str(trace_dir), str(tasks_dir), str(report_dir), "k", "http://j", "m")

    raw = (report_dir / "T001_abc.json").read_text(encoding="utf-8")
    parsed = json.loads(raw, parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)))
    assert parsed["total_turns"] is None
    assert parsed["wall_time_s"] is None
