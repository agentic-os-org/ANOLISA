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

import json
import subprocess
import sys
from pathlib import Path


def test_generate_trial_reports_exits_1_on_duplicate_task_yaml_key(
    tmp_path: Path,
) -> None:
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    tasks_dir = tmp_path / "tasks"
    task_dir = tasks_dir / "T001"
    task_dir.mkdir(parents=True)
    (task_dir / "task.yaml").write_text("task_id: T001\ntask_id: T001\n", encoding="utf-8")

    trace_dir = tmp_path / "traces"
    trace_dir.mkdir()
    (trace_dir / "T001_abc.jsonl").write_text(
        json.dumps({"type": "trace_end", "passed": True}) + "\n", encoding="utf-8"
    )
    out_dir = tmp_path / "reports"

    proc = subprocess.run(
        [
            sys.executable,
            str(scripts / "generate_trial_reports.py"),
            "--trace-dir",
            str(trace_dir),
            "--tasks-dir",
            str(tasks_dir),
            "--output-dir",
            str(out_dir),
            "--judge-api-key",
            "dummy",
            "--judge-model",
            "dummy",
        ],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 1
    assert "failed to read task metadata" in proc.stderr
    assert "Traceback" not in proc.stderr
