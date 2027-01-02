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
import math
import stat
from pathlib import Path
from typing import Any

import yaml
from trace_events import EXECUTION_EVENTS, TRIAL_EVIDENCE

from yaml_validation import load_yaml_unique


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


def _resolve_task_manifest(
    task_id: str,
    tasks_dir: str,
    *,
    resolved_root: Path | None = None,
    validate_id: bool = True,
) -> Path | None:
    """Validate task containment and return a regular manifest path if present."""
    clean_id = _validate_task_id(task_id) if validate_id else task_id
    root = Path(tasks_dir)
    if resolved_root is None:
        resolved_root = root.resolve()
    candidate_dir = root / clean_id
    try:
        resolved_dir = candidate_dir.resolve()
    except RuntimeError as exc:
        raise ValueError(
            f"Symlink loop while resolving task directory for {task_id!r}"
        ) from exc
    if resolved_dir.parent != resolved_root:
        raise ValueError(
            f"Task directory for {task_id!r} escapes tasks directory {tasks_dir}"
        )
    yaml_path = candidate_dir / "task.yaml"
    try:
        resolved_yaml = yaml_path.resolve()
    except RuntimeError as exc:
        raise ValueError(
            f"Symlink loop while resolving task manifest for {task_id!r}"
        ) from exc
    if resolved_yaml.parent != resolved_dir:
        raise ValueError(
            f"Task manifest for {task_id!r} escapes task directory {candidate_dir}"
        )
    try:
        mode = yaml_path.stat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        return None
    if not stat.S_ISREG(mode):
        return None
    return yaml_path


def load_task_info(task_id: str, tasks_dir: str, *, selected: dict | None = None) -> dict[str, Any]:
    """Project task metadata while retaining the reports' fallback and limits."""
    if selected is not None:
        return selected.get(task_id, {"task_id": task_id, "error": "task.yaml not found"})
    yaml_path = _resolve_task_manifest(task_id, tasks_dir)
    if yaml_path is None:
        return {"task_id": task_id, "error": "task.yaml not found"}
    with yaml_path.open(encoding="utf-8") as file:
        try:
            data = load_yaml_unique(file)
        except RecursionError:
            raise ValueError(
                f"task.yaml is nested too deeply to load: {yaml_path}"
            ) from None
    if not isinstance(data, dict):
        return {"task_id": task_id, "error": "task.yaml must contain a mapping"}
    return project_task(task_id, data)


def index_report_tasks(tasks_dir: str, task_ids: set[str], *, inputs: list[Path] | None = None) -> dict:
    """Index selected task definitions by the same declared ID used by the runner."""
    selected = {}
    root = Path(tasks_dir)
    if not root.is_dir():
        return selected
    resolved_root = root.resolve()
    for entry in sorted(root.iterdir()):
        dir_name = entry.name
        try:
            if not entry.is_symlink():
                if not entry.is_dir():
                    continue
                candidate_manifest = entry / "task.yaml"
                # Check is_symlink() before exists() so dangling symlinks are
                # still validated on Python 3.11 (where glob skips them).
                if (
                    not candidate_manifest.is_symlink()
                    and not candidate_manifest.exists()
                ):
                    continue
            manifest_path = _resolve_task_manifest(
                dir_name,
                tasks_dir,
                resolved_root=resolved_root,
                validate_id=False,
            )
            if manifest_path is None:
                continue
            with manifest_path.open(encoding="utf-8") as stream:
                # A directory name need not match the declared task ID. Protect
                # each definition we read, even if it describes a different task.
                if inputs is not None:
                    inputs.append(manifest_path)
                try:
                    data = load_yaml_unique(stream)
                except RecursionError:
                    raise ValueError(
                        f"task.yaml is nested too deeply to load: {manifest_path}"
                    ) from None
        except (ValueError, RuntimeError, yaml.YAMLError, UnicodeDecodeError, OSError):
            if dir_name in task_ids:
                raise
            continue
        if not isinstance(data, dict):
            continue
        task_id = data.get("task_id", dir_name)
        if isinstance(task_id, str) and task_id in task_ids:
            if task_id in selected:
                raise ValueError(f"Multiple task definitions declare {task_id!r}")
            selected[task_id] = project_task(task_id, data)
    return selected


def _list_metadata(value: Any) -> list:
    """Treat list-valued task metadata that is null or non-list as absent."""
    return value if isinstance(value, list) else []


def _text_metadata(value: Any) -> str:
    """Treat non-string task metadata as absent text."""
    return value if isinstance(value, str) else ""


def _dimension_names(value: Any) -> list[str]:
    """Keep only non-blank string entries from primary_dimensions."""
    if not isinstance(value, list):
        return []
    return [name for name in value if isinstance(name, str) and name.strip()]


def project_task(task_id: str, data: dict) -> dict[str, Any]:
    prompt = data.get("prompt")
    prompt_text = _text_metadata(prompt.get("text") if isinstance(prompt, dict) else "")
    reference_solution = _text_metadata(data.get("reference_solution"))
    return {
        "task_id": data.get("task_id", task_id),
        "task_name": _text_metadata(data.get("task_name")),
        "category": _text_metadata(data.get("category")),
        "difficulty": _text_metadata(data.get("difficulty")),
        "prompt": prompt_text[:300],
        "scoring_components": _list_metadata(data.get("scoring_components", [])),
        "judge_rubric": _text_metadata(data.get("judge_rubric")),
        "reference_solution": reference_solution[:300],
        "primary_dimensions": _dimension_names(data.get("primary_dimensions", [])),
    }


def resolve_task_id(trace_filename: str) -> str:
    """Drop only the final trial suffix, preserving underscores in task IDs."""
    return trace_filename.removesuffix(".jsonl").rsplit("_", 1)[0]


class InvalidTrialEvidence(ValueError):
    """The report must discard this trial's grade and skip classification."""


class ConflictingTraceId(InvalidTrialEvidence):
    """A trial report cannot combine evidence from different tasks or traces."""


class DuplicateTraceField(InvalidTrialEvidence):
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
    uncovered = None
    trace_end = None
    missing = object()
    trace_id = missing
    started = False
    evidence_seen = False
    task_id = resolve_task_id(Path(trace_path).name)
    with open(trace_path, encoding="utf-8-sig") as file:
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
                declared = event["trace_id"]
                if trace_id is missing:
                    trace_id = declared
                elif type(declared) is not type(trace_id) or declared != trace_id:
                    raise ConflictingTraceId(f"Conflicting trace_id at line {number}")
            if event.get("type") == "trace_start":
                # Match the grader even when both headers carry the same ID.
                if started:
                    raise InvalidTrialEvidence(f"second trace_start at line {number}")
                if evidence_seen:
                    raise InvalidTrialEvidence(f"trial evidence before trace_start at line {number}")
                started = True
            kind = event.get("type")
            if kind in TRIAL_EVIDENCE:
                evidence_seen = True
            if trace_end is not None and kind in EXECUTION_EVENTS:
                raise InvalidTrialEvidence(f"{kind} after trace_end at line {number}")
            # Legacy traces can continue without a trace_end. Only another
            # grade can cover the additional execution, not a later summary.
            if kind == "grading_result":
                grading = event
                uncovered = None
            elif grading is not None and kind in EXECUTION_EVENTS and uncovered is None:
                uncovered = f"{kind} after grading_result at line {number}"
            if kind == "trace_end":
                if trace_end is not None:
                    raise InvalidTrialEvidence(f"second trace_end at line {number}")
                # Native runs write trace_end even when the loop raises.
                # Older archives can still contain a grade for that attempt.
                if event.get("failure_modes"):
                    raise InvalidTrialEvidence(
                        f"trace_end.failure_modes records an execution failure at line {number}"
                    )
                trace_end = event
    if uncovered is not None:
        raise InvalidTrialEvidence(uncovered)
    return grading, trace_end


def normalize_trace_end(trace_end: dict[str, Any] | None) -> dict[str, Any] | None:
    """Keep usable trace-end timing values and replace malformed ones with null.

    Archived traces are external evidence.  In particular, JSON booleans are
    integers in Python, and non-finite numbers can otherwise leak into reports
    as ``true`` or ``Infinity``.  Preserve the event and all unrelated fields,
    while making the two fields consumed by the report writers safe for JSON
    output and summary calculations.
    """
    if not isinstance(trace_end, dict):
        return None

    normalized = dict(trace_end)
    total_turns = normalized.get("total_turns")
    if (
        type(total_turns) is not int
        or total_turns < 0
    ):
        normalized["total_turns"] = None

    wall_time_s = normalized.get("wall_time_s")
    wall_time_is_finite = False
    if type(wall_time_s) in (int, float):
        try:
            wall_time_is_finite = math.isfinite(wall_time_s)
        except (OverflowError, ValueError):
            # JSON integers can exceed the range that Python can coerce to float.
            wall_time_is_finite = False
    if not wall_time_is_finite or wall_time_s < 0:
        normalized["wall_time_s"] = None

    return normalized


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
