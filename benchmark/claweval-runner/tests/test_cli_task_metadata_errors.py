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

"""CLI task metadata errors should print one diagnostic instead of a traceback."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

RUNNER = Path(__file__).resolve().parents[1]
SCRIPTS = RUNNER / "scripts"
ANALYZE = SCRIPTS / "analyze.py"
PROMPT_TASK = SCRIPTS / "prompt_task.py"


def _run(script: Path, args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(script), *args],
        cwd=RUNNER,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=30,
    )


@pytest.mark.parametrize(
    "task_yaml",
    [
        "prompt: [\n",
        "task_id: A\ntask_id: B\n",
        "- not-a-mapping\n",
        "task_name: missing id\n",
        "task_id: '   '\n",
    ],
    ids=["invalid-yaml", "duplicate-key", "non-mapping", "missing-task-id", "blank-task-id"],
)
def test_prompt_task_reports_task_metadata_error_without_traceback(
    tmp_path: Path, task_yaml: str
) -> None:
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    (task_dir / "task.yaml").write_text(task_yaml, encoding="utf-8")
    config = tmp_path / "openclaw.json"
    config.write_text("{}\n", encoding="utf-8")

    result = _run(
        PROMPT_TASK,
        [str(task_dir), "--config", str(config)],
        {**os.environ, "PYTHONUTF8": "1"},
    )

    output = result.stdout + result.stderr
    assert result.returncode == 1
    assert "Invalid task YAML" in output
    assert "Traceback" not in output


@pytest.mark.parametrize(
    "task_yaml",
    ["prompt: [\n", "task_id: A\ntask_id: B\n"],
    ids=["invalid-yaml", "duplicate-key"],
)
def test_analyze_reports_task_metadata_error_without_traceback(
    tmp_path: Path, task_yaml: str
) -> None:
    stub = tmp_path / "stub"
    stub.mkdir()
    (stub / "openai.py").write_text("class OpenAI:\n    pass\n", encoding="utf-8")
    tasks = tmp_path / "tasks"
    (tasks / "A").mkdir(parents=True)
    (tasks / "A" / "task.yaml").write_text(task_yaml, encoding="utf-8")
    run = tmp_path / "run"
    run.mkdir()
    (run / "batch_results.json").write_text(
        json.dumps(
            [
                {
                    "task_id": "A",
                    "trials": [
                        {
                            "trial": 1,
                            "passed": True,
                            "task_score": 1.0,
                            "trace": "A_1.jsonl",
                        }
                    ],
                }
            ]
        ),
        encoding="utf-8",
    )
    (run / "batch_summary.json").write_text(
        json.dumps({"trials_per_task": 1, "mean_pass_at_1": 1.0}),
        encoding="utf-8",
    )
    (run / "A_1.jsonl").write_text(
        '{"type":"trace_start","task_id":"A"}\n'
        '{"type":"grading_result","task_id":"A","passed":true,"task_score":1.0,"scores":{}}\n'
        '{"type":"trace_end"}\n',
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "PYTHONUTF8": "1",
        "PYTHONPATH": os.pathsep.join(
            [str(stub), str(RUNNER / "src"), str(SCRIPTS)]
        ),
    }

    result = _run(
        ANALYZE,
        [
            "-t",
            str(run),
            "--tasks-dir",
            str(tasks),
            "-o",
            str(tmp_path / "out"),
            "--judge-api-key",
            "x",
            "--judge-model",
            "y",
        ],
        env,
    )

    assert result.returncode == 1
    assert "cannot generate trial reports" in result.stderr
    assert "Traceback" not in result.stderr
