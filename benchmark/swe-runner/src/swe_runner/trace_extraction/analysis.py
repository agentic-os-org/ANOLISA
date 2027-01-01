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

"""Trace file analysis and statistics computation."""

import json
import logging
import math
import os
import stat
from collections import Counter
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any, TypeGuard

from swe_runner.trace_extraction.helpers import (
    ExtractionError,
    _format_metric,
    _mean,
    _read_unique_json,
    _safe_int,
    _trimmed_mean,
    resolve_trace_io_path,
    trace_directory_name,
)

logger = logging.getLogger(__name__)

_TRACE_NUMERIC_FIELDS = (
    "llm_turn_count",
    "total_cache_read_tokens",
    "total_cache_write_tokens",
    "total_reasoning_tokens",
    "total_reported_tokens",
    "max_step_input_tokens",
    "max_step_output_tokens",
    "tool_call_count",
    "tool_result_count",
    "failed_tool_result_count",
    "tool_result_chars",
    "tool_result_lines",
    "tool_result_tokens_approx",
    "exec_command_count",
    "pytest_command_count",
    "git_diff_command_count",
    "search_command_count",
    "file_read_tool_count",
    "file_edit_tool_count",
)
_TRACE_COUNTER_FIELDS = ("tool_call_counts", "tool_result_counts")


def _escape_model_component(name: str) -> str:
    """Escape combination delimiters inside one literal model name."""
    escaped: list[str] = []
    for character in name:
        if character == "\\":
            escaped.append("\\\\")
        elif character == ";":
            escaped.append("\\;")
        else:
            escaped.append(character)
    return "".join(escaped)


def _is_recorded_model(value: object) -> TypeGuard[str]:
    """Return True for a non-blank recorded model string."""
    if not isinstance(value, str):
        return False
    return bool(value.strip())


def _raw_model_names(trace_data: dict[str, Any]) -> list[str]:
    """Collect recorded model names in stable first-seen order."""
    models = trace_data.get("models") or []
    names: list[str] = []
    if isinstance(models, str):
        if _is_recorded_model(models):
            names.append(models)
    elif isinstance(models, list):
        for name in models:
            if _is_recorded_model(name) and name not in names:
                names.append(name)
    if names:
        return names

    single_model = trace_data.get("model")
    if _is_recorded_model(single_model):
        return [single_model]

    steps = trace_data.get("steps")
    if not isinstance(steps, list):
        return []
    for step in steps:
        if not isinstance(step, dict):
            continue
        model = step.get("model")
        if _is_recorded_model(model) and model not in names:
            names.append(model)
    return names


def _format_model_group(names: list[str]) -> str:
    """Join escaped model names with the unescaped combination separator."""
    parts: list[str] = []
    for name in names:
        if name:
            parts.append(_escape_model_component(name))
    return ";".join(parts)


def _extract_model_value(trace_data: dict[str, Any]) -> str:
    """Extract a stable, unambiguous model display value from trace JSON."""
    return _format_model_group(_raw_model_names(trace_data))


def _trace_identity(trace_file: Path) -> tuple[int, int] | Path:
    """Include hard links in alias detection where file IDs are available."""
    try:
        resolved = trace_file.resolve()
    except (OSError, RuntimeError) as exc:
        raise ExtractionError(f"Cannot resolve trace file {trace_file}: {exc}") from exc
    try:
        info = resolved.stat()
    except FileNotFoundError:
        # Leave missing-file diagnostics to the trace reader.
        return resolved
    except OSError as exc:
        raise ExtractionError(f"Cannot identify trace file {trace_file}: {exc}") from exc
    return (info.st_dev, info.st_ino) if info.st_ino else resolved


def _iter_trace_files(trace_root: str | Path) -> Iterator[tuple[str, Path]]:
    """Yield trace JSON files under <trace_root>/<instance_id>/trace*.json."""
    root = resolve_trace_io_path(trace_root, label="trace_root", expect_dir=True)
    try:
        children = sorted(root.iterdir())
    except FileNotFoundError as exc:
        raise ExtractionError(f"Trace directory not found: {root}") from exc
    except NotADirectoryError as exc:
        raise ExtractionError(f"Trace path must be a directory: {root}") from exc
    except OSError as exc:
        raise ExtractionError(f"Cannot scan trace directory {root}: {exc}") from exc

    for instance_dir in children:
        # glob can hide scan errors. An unreadable case would look empty,
        # causing the exporter to retire its previous detail CSV.
        try:
            if not stat.S_ISDIR(instance_dir.stat().st_mode):
                continue
            traces = sorted(path for path in instance_dir.iterdir() if path.match("trace*.json"))
        except OSError as exc:
            raise ExtractionError(f"Cannot scan trace directory {instance_dir}: {exc}") from exc
        for trace_file in traces:
            yield instance_dir.name, trace_file


def _iter_selected_trace_files(trace_files: Sequence[str | Path]) -> Iterator[tuple[str, Path]]:
    """Normalize case directories for an explicit trace selection."""
    resolved_files = [resolve_trace_io_path(path, label="trace_files", expect_file=True) for path in trace_files]
    case_names: dict[tuple[int, int], str] = {}
    for trace_file in sorted(resolved_files):
        parent = trace_file.absolute().parent
        try:
            # A literal ".." is not a case ID. Follow the actual path since
            # the preceding component may itself be a directory symlink.
            if parent.name == "..":
                parent = parent.resolve(strict=True)
                trace_file = parent / trace_file.name
            # Share one spelling on case-insensitive filesystems. lstat keeps
            # separately named directory symlinks as distinct logical cases.
            info = parent.lstat()
        except FileNotFoundError:
            # Preserve the trace reader's missing-file diagnostic.
            info = None
        except OSError as exc:
            raise ExtractionError(f"Cannot identify case for trace file {trace_file}: {exc}") from exc
        instance_id = parent.name
        if info is not None and info.st_ino:
            instance_id = case_names.setdefault((info.st_dev, info.st_ino), instance_id)
        yield instance_id, trace_file


def _trace_instance_id(directory: str, trace: dict[str, Any], directory_path: Path | None = None) -> str:
    # The recorder can put distinct cases in the same sanitized directory.
    # Keep directory grouping for imported traces and manually renamed cases.
    issue_id = trace.get("issue_id")
    if (
        trace.get("source") == "openclaw-jsonl"
        and isinstance(issue_id, str)
        and issue_id.isprintable()
        and issue_id.strip(" .")
    ):
        sanitized = trace_directory_name(issue_id)
        if sanitized == directory:
            return issue_id
        # On a case-insensitive filesystem two case variants can be the same
        # recorded directory.  Compare filesystem identity rather than the
        # spelling, so a genuinely renamed directory on a case-sensitive
        # filesystem still wins.
        if directory_path is not None:
            try:
                if os.path.samefile(directory_path.parent / sanitized, directory_path):
                    return issue_id
            except OSError:
                pass
    return directory


def _read_trace_object(trace_file: Path) -> dict[str, Any]:
    """Read a trace JSON object with input failures attributed to its path."""
    try:
        trace_data = _read_unique_json(trace_file, kind="trace", encoding="utf-8-sig")
    except (OSError, ValueError, RecursionError) as exc:
        raise ExtractionError(f"Failed to read trace file {trace_file}: {exc}") from exc
    if not isinstance(trace_data, dict):
        raise ExtractionError(f"Trace file {trace_file} must contain a JSON object")
    return trace_data


def _json_counter_value(value: Any) -> str:
    if not isinstance(value, dict):
        return "{}"
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _counter_from_mapping(value: Any) -> Counter[str]:
    if not isinstance(value, dict):
        return Counter()
    counter: Counter[str] = Counter()
    for raw_key, raw_value in value.items():
        if (
            isinstance(raw_key, str)
            and isinstance(raw_value, int)
            and not isinstance(raw_value, bool)
            and raw_value >= 0
        ):
            counter[raw_key] += raw_value
    return counter


def _counter_from_row(row: dict[str, str | int], key: str) -> Counter[str]:
    value = row.get(key)
    if not isinstance(value, str) or not value:
        return Counter()
    try:
        return _counter_from_mapping(json.loads(value))
    except json.JSONDecodeError:
        return Counter()


def _is_int(value: object) -> TypeGuard[int]:
    """Return True for integer measurements, excluding booleans."""
    return isinstance(value, int) and not isinstance(value, bool)


def _format_invalid_trim_ratio(trim_ratio: object) -> str:
    """Format an invalid trim_ratio without converting or formatting unbounded ints."""
    if _is_int(trim_ratio):
        if trim_ratio.bit_length() > 256:
            sign = "-" if trim_ratio < 0 else ""
            return f"<{sign}int with {trim_ratio.bit_length()} bits>"
        return repr(trim_ratio)
    try:
        return repr(trim_ratio)
    except ValueError:
        return f"<{type(trim_ratio).__name__}>"


def validate_trim_ratio(trim_ratio: float) -> None:
    """Check the tail fraction for both CLI requests and direct analysis calls."""
    if isinstance(trim_ratio, bool):
        raise ExtractionError(f"trim_ratio must be in [0, 0.5), got {trim_ratio!r}")
    if isinstance(trim_ratio, int):
        if trim_ratio != 0:
            raise ExtractionError(
                f"trim_ratio must be in [0, 0.5), got {_format_invalid_trim_ratio(trim_ratio)}"
            )
        return
    if not isinstance(trim_ratio, float) or not math.isfinite(trim_ratio) or not 0 <= trim_ratio < 0.5:
        raise ExtractionError(f"trim_ratio must be in [0, 0.5), got {_format_invalid_trim_ratio(trim_ratio)}")


def _usage_samples(rows: list[dict[str, str | int]]) -> tuple[list[int], list[int], list[int], list[int]]:
    """Exclude diagnostic strings per field and only sum tokens from the same execution."""
    step_counts = [val for row in rows if _is_int(val := row["total_steps"])]
    input_tokens_list = [val for row in rows if _is_int(val := row["total_input_tokens"])]
    output_tokens_list = [val for row in rows if _is_int(val := row["total_output_tokens"])]
    total_tokens_list = [
        inp + out
        for row in rows
        if _is_int(inp := row["total_input_tokens"]) and _is_int(out := row["total_output_tokens"])
    ]
    return step_counts, input_tokens_list, output_tokens_list, total_tokens_list


def analyze_trace_files(
    trace_root: str | Path,
    trim_ratio: float = 0.1,
    trace_files: Sequence[str | Path] | None = None,
    include_metrics: bool = False,
) -> tuple[list[dict[str, str | int]], list[dict[str, str | int]]]:
    """Analyze trace JSON files and return per-trace and per-instance rows."""
    validate_trim_ratio(trim_ratio)

    per_trace_rows: list[dict[str, str | int]] = []
    grouped_rows: dict[str, list[dict[str, str | int]]] = {}
    grouped_counters: dict[str, dict[str, Counter[str]]] = {}

    if trace_files is not None:
        resolved_files = [resolve_trace_io_path(path, label="trace_files", expect_file=True) for path in trace_files]
        file_iter = _iter_selected_trace_files(resolved_files)
    else:
        resolved_root = resolve_trace_io_path(trace_root, label="trace_root", expect_dir=True)
        file_iter = _iter_trace_files(resolved_root)

    seen_paths: set[tuple[str, tuple[int, int] | Path]] = set()
    seen_cases: set[tuple[str, tuple[int, int] | Path]] = set()
    for directory, trace_file in file_iter:
        identity = _trace_identity(trace_file)
        if (directory, identity) in seen_paths:
            continue
        seen_paths.add((directory, identity))
        trace_data = _read_trace_object(trace_file)

        # Directory aliases can restore the same recorded ID. Legacy
        # traces still belong to each of their named cases separately.
        instance_id = _trace_instance_id(directory, trace_data, trace_file.parent)
        if (instance_id, identity) in seen_cases:
            continue
        seen_cases.add((instance_id, identity))
        task_id = trace_data.get("session_id") or trace_file.stem
        model_value = _extract_model_value(trace_data)
        input_tokens = _safe_int(trace_data.get("total_input_tokens"))
        output_tokens = _safe_int(trace_data.get("total_output_tokens"))
        total_steps = _safe_int(trace_data.get("total_steps"))

        def _metric_cell(converted: int | None, raw: object) -> str | int:
            # 无效测量保留原始值落表（诊断可见），有效测量按 int 参与
            # 后续统计（统计层按 isinstance(int) 过滤排除无效值）。
            if converted is None:
                return raw if isinstance(raw, str) else str(raw)
            return converted

        row: dict[str, str | int] = {
            "instance_id": instance_id,
            "task_id": str(task_id),
            "model": model_value,
            "total_input_tokens": _metric_cell(input_tokens, trace_data.get("total_input_tokens")),
            "total_output_tokens": _metric_cell(output_tokens, trace_data.get("total_output_tokens")),
            "total_steps": _metric_cell(total_steps, trace_data.get("total_steps")),
        }
        if include_metrics:
            if instance_id not in grouped_counters:
                grouped_counters[instance_id] = {field: Counter() for field in _TRACE_COUNTER_FIELDS}
            counters = grouped_counters[instance_id]
            for field in _TRACE_NUMERIC_FIELDS:
                row[field] = _metric_cell(_safe_int(trace_data.get(field)), trace_data.get(field))
            for field in _TRACE_COUNTER_FIELDS:
                value = trace_data.get(field)
                row[field] = _json_counter_value(value)
                counters[field].update(_counter_from_mapping(value))
        per_trace_rows.append(row)
        grouped_rows.setdefault(instance_id, []).append(row)

    per_instance_rows: list[dict[str, str | int]] = []
    for instance_id in sorted(grouped_rows):
        rows = grouped_rows[instance_id]
        step_counts, input_tokens_list, output_tokens_list, total_tokens_list = _usage_samples(rows)
        summary_row: dict[str, str | int] = {
            "instance_id": instance_id,
            "execution_count": len(rows),
            "avg_steps": _format_metric(_mean(step_counts)),
            "min_steps": min(step_counts) if step_counts else 0,
            "max_steps": max(step_counts) if step_counts else 0,
            "avg_input_tokens": _format_metric(_mean(input_tokens_list)),
            "avg_output_tokens": _format_metric(_mean(output_tokens_list)),
            "avg_total_tokens": _format_metric(_mean(total_tokens_list)),
            "trimmed_avg_input_tokens": _format_metric(_trimmed_mean(input_tokens_list, trim_ratio)),
            "trimmed_avg_output_tokens": _format_metric(_trimmed_mean(output_tokens_list, trim_ratio)),
            "trimmed_avg_total_tokens": _format_metric(_trimmed_mean(total_tokens_list, trim_ratio)),
            "min_total_tokens": min(total_tokens_list) if total_tokens_list else 0,
            "max_total_tokens": max(total_tokens_list) if total_tokens_list else 0,
        }
        if include_metrics:
            for field in _TRACE_NUMERIC_FIELDS:
                values = [val for row in rows if _is_int(val := row[field])]
                summary_row[f"avg_{field}"] = _format_metric(_mean(values))
            for field in _TRACE_COUNTER_FIELDS:
                counter = grouped_counters[instance_id][field]
                summary_row[field] = json.dumps(
                    dict(sorted(counter.items())),
                    sort_keys=True,
                    ensure_ascii=False,
                    separators=(",", ":"),
                    allow_nan=False,
                )
        per_instance_rows.append(summary_row)

    return per_trace_rows, per_instance_rows
