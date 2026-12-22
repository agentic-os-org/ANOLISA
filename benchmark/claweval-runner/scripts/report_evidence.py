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

"""Common task and trace evidence for the standalone reporting scripts."""

import json
from pathlib import Path
from typing import Any

import yaml


def load_task_info(task_id: str, tasks_dir: str, *, selected: dict | None = None) -> dict[str, Any]:
    """Project task metadata while retaining the reports' fallback and limits."""
    if selected is not None:
        return selected.get(task_id, {"task_id": task_id, "error": "task.yaml not found"})
    yaml_path = Path(tasks_dir) / task_id / "task.yaml"
    if not yaml_path.is_file():
        return {"task_id": task_id, "error": "task.yaml not found"}
    with yaml_path.open() as file:
        data = yaml.safe_load(file)
    return project_task(task_id, data)


def index_report_tasks(tasks_dir: str, task_ids: set[str]) -> dict:
    """Index selected task definitions by the same declared ID used by the runner."""
    selected = {}
    for path in sorted(Path(tasks_dir).glob("*/task.yaml")):
        try:
            with path.open(encoding="utf-8") as stream:
                data = yaml.safe_load(stream)
        except (yaml.YAMLError, UnicodeDecodeError):
            if path.parent.name in task_ids:
                raise
            continue
        if not isinstance(data, dict):
            continue
        task_id = data.get("task_id", path.parent.name)
        if isinstance(task_id, str) and task_id in task_ids:
            if task_id in selected:
                raise ValueError(f"Multiple task definitions declare {task_id!r}")
            selected[task_id] = project_task(task_id, data)
    return selected


def project_task(task_id: str, data: dict) -> dict[str, Any]:
    return {
        "task_id": data.get("task_id", task_id),
        "task_name": data.get("task_name", ""),
        "category": data.get("category", ""),
        "difficulty": data.get("difficulty", ""),
        "prompt": data.get("prompt", {}).get("text", "")[:300],
        "scoring_components": data.get("scoring_components", []),
        "judge_rubric": data.get("judge_rubric", ""),
        "reference_solution": data.get("reference_solution", "")[:300],
        "primary_dimensions": data.get("primary_dimensions", []),
    }


class ConflictingTraceId(ValueError):
    """A trial report cannot combine events from different traces."""


def load_grading_result(
    trace_path: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Read the last grade and trace end from a single trial."""
    grading = None
    trace_end = None
    missing = object()
    trace_id = missing
    with open(trace_path, encoding="utf-8") as file:
        for number, line in enumerate(file, 1):
            event = json.loads(line)
            # Legacy events may omit the ID. A later grade cannot undo a conflict.
            if "trace_id" in event:
                if trace_id is missing:
                    trace_id = event["trace_id"]
                elif event["trace_id"] != trace_id:
                    raise ConflictingTraceId(f"Conflicting trace_id at line {number}")
            if event.get("type") == "grading_result":
                grading = event
            if event.get("type") == "trace_end":
                trace_end = event
    return grading, trace_end


def grading_error(grading: dict | None, task_id: str) -> str | None:
    """Require a boolean outcome and check task identity when available."""
    if not grading:
        return "No grading_result found in trace"
    if grading.get("task_id", task_id) != task_id:
        return (
            f"grading_result task_id {grading['task_id']!r} does not match {task_id!r}"
        )
    if not isinstance(grading.get("passed"), bool):
        return "grading_result passed must be a boolean"
    return None
