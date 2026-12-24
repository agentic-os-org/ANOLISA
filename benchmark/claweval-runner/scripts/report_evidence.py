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

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import yaml


def _validate_task_id(task_id: str) -> str:
    """Reject empty, path-separator, or escaping task identifiers."""
    if (
        not isinstance(task_id, str)
        or not task_id
        or not task_id.strip()
        or task_id != task_id.strip()
        or "\x00" in task_id
        or task_id in (".", "..")
        or "/" in task_id
        or "\\" in task_id
    ):
        raise ValueError(f"Invalid task_id for task metadata: {task_id!r}")
    candidate_rel = Path(task_id)
    if (
        candidate_rel.is_absolute()
        or candidate_rel.name != task_id
        or len(candidate_rel.parts) != 1
    ):
        raise ValueError(f"Invalid task_id for task metadata: {task_id!r}")
    return task_id


def load_task_info(task_id: str, tasks_dir: str, *, selected: dict | None = None) -> dict[str, Any]:
    """Project task metadata while retaining the reports' fallback and limits."""
    if selected is not None:
        return selected.get(task_id, {"task_id": task_id, "error": "task.yaml not found"})
    clean_id = _validate_task_id(task_id)
    root = Path(tasks_dir)
    resolved_root = root.resolve()
    candidate_dir = root / clean_id
    resolved_dir = candidate_dir.resolve()
    if resolved_dir.parent != resolved_root:
        raise ValueError(f"Task directory for {task_id!r} escapes tasks directory {tasks_dir}")
    yaml_path = candidate_dir / "task.yaml"
    if not yaml_path.is_file():
        return {"task_id": task_id, "error": "task.yaml not found"}
    if yaml_path.resolve().parent != resolved_dir:
        raise ValueError(f"Task manifest for {task_id!r} escapes task directory {candidate_dir}")
    with yaml_path.open(encoding="utf-8") as file:
        data = yaml.safe_load(file)
    if not isinstance(data, dict):
        return {"task_id": task_id, "error": "task.yaml must contain a mapping"}
    return project_task(task_id, data)


def index_report_tasks(tasks_dir: str, task_ids: set[str]) -> dict:
    """Index selected task definitions by the same declared ID used by the runner."""
    selected = {}
    for path in sorted(Path(tasks_dir).glob("*/task.yaml")):
        try:
            with path.open(encoding="utf-8") as stream:
                data = yaml.safe_load(stream)
        except (yaml.YAMLError, UnicodeDecodeError, OSError):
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
    prompt = data.get("prompt")
    prompt_text = prompt.get("text") if isinstance(prompt, dict) else ""
    if not isinstance(prompt_text, str):
        prompt_text = ""
    reference_solution = data.get("reference_solution")
    if not isinstance(reference_solution, str):
        reference_solution = ""
    return {
        "task_id": data.get("task_id", task_id),
        "task_name": data.get("task_name", ""),
        "category": data.get("category", ""),
        "difficulty": data.get("difficulty", ""),
        "prompt": prompt_text[:300],
        "scoring_components": data.get("scoring_components", []),
        "judge_rubric": data.get("judge_rubric", ""),
        "reference_solution": reference_solution[:300],
        "primary_dimensions": data.get("primary_dimensions", []),
    }


def resolve_task_id(trace_filename: str) -> str:
    """Drop only the final trial suffix, preserving underscores in task IDs."""
    return trace_filename.removesuffix(".jsonl").rsplit("_", 1)[0]


class ConflictingTraceId(ValueError):
    """A trial report cannot combine evidence from different tasks or traces."""


class DuplicateTraceField(ValueError):
    """A trace event cannot carry two values for the same JSON field."""


def _unique_trace_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    for key, value in pairs:
        if key in fields:
            raise DuplicateTraceField(f"duplicate field {key!r} in trace JSON object")
        fields[key] = value
    return fields


def load_grading_result(
    trace_path: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Read the last grade and trace end from a single trial."""
    grading = None
    trace_end = None
    missing = object()
    trace_id = missing
    task_id = resolve_task_id(Path(trace_path).name)
    with open(trace_path, encoding="utf-8") as file:
        for number, line in enumerate(file, 1):
            try:
                event = json.loads(line, object_pairs_hook=_unique_trace_fields)
            except DuplicateTraceField as exc:
                raise DuplicateTraceField(f"{exc} at line {number}") from exc
            if not isinstance(event, dict):
                continue
            # Filenames select the task and rubric. Legacy grades may carry
            # no task ID, leaving the header as the only identity check.
            if (
                event.get("type") == "trace_start"
                and event.get("task_id", task_id) != task_id
            ):
                raise ConflictingTraceId(
                    f"Conflicting trace_start task_id at line {number}"
                )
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
