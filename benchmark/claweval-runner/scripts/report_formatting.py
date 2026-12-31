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

"""Shared trial table and rendering contract for batch reports."""

import csv
import io
import json
import math
import ntpath
import os
import posixpath
import re
import sys
import unicodedata
from collections import Counter
from decimal import Decimal, InvalidOperation
from itertools import zip_longest
from pathlib import PurePath, PurePosixPath, PureWindowsPath
from typing import Any, Callable, TextIO


def same_report_value(first: Any, second: Any) -> bool:
    """Compare JSON values without treating a boolean as a numeric score."""
    pending: list[tuple[Any, Any]] = [(first, second)]
    while pending:
        a, b = pending.pop()
        if isinstance(a, dict):
            if not isinstance(b, dict) or a.keys() != b.keys():
                return False
            pending.extend((value, b[key]) for key, value in a.items())
        elif isinstance(a, list):
            if not isinstance(b, list) or len(a) != len(b):
                return False
            pending.extend(zip(a, b))
        elif isinstance(a, bool) != isinstance(b, bool) or a != b:
            return False
    return True


def index_trial_report(
    reports: dict[str, dict],
    conflicts: set[str],
    trace_file: str,
    report: dict,
) -> None:
    """Keep identical copies but never pick conflicting evidence by file order."""
    if trace_file in conflicts:
        return
    if trace_file in reports and not same_report_value(reports[trace_file], report):
        del reports[trace_file]
        conflicts.add(trace_file)
        print(f"Skipping conflicting reports for {trace_file}", file=sys.stderr)
        return
    reports[trace_file] = report


def _scores_disagree(current: object, saved: object) -> bool:
    # Only compare recorded JSON numbers. Older archives can omit either side.
    return (
        type(current) in (int, float)
        and type(saved) in (int, float)
        and current != saved
    )


def unambiguous_reports(data: list, reports: dict | None) -> dict:
    """A saved filename cannot distinguish runs in different directories."""
    if not reports:
        return {}
    owners: Counter[str] = Counter()
    for task in data:
        for trial in task.get("trials", []):
            if trial.get("error"):
                continue
            path = trial.get("trace") or trial.get("trace_file")
            if not isinstance(path, str) or not path:
                continue
            name = trace_filename(path)
            report = reports.get(name)
            # Legacy reports without a task ID need a unique name across tasks.
            if report and report.get("task_id", task["task_id"]) == task["task_id"]:
                owners[name] += 1
    return {name: reports[name] for name, count in owners.items() if count == 1}


def compatible_report(task_id: str, trial: dict, report: dict | None) -> dict | None:
    """Match saved diagnoses to the task, verdict and recorded scores."""
    if not report or trial.get("error"):
        return None
    # Older reports may omit task_id. Do not attach an explicit mismatch.
    if report.get("task_id", task_id) != task_id:
        return None
    # A report can have the right task and trace filename while carrying a
    # diagnosis from a different trial. Keep legacy reports without an
    # explicit trial_id usable, but never attach an explicit mismatch.
    saved_trial_id = report.get("trial_id")
    if isinstance(saved_trial_id, str) and saved_trial_id:
        expected_trial_id = extract_trial_hash(trial.get("trace", ""))
        if expected_trial_id and saved_trial_id != expected_trial_id:
            return None
    passed = trial.get("passed")
    status = report.get("status")
    # Both exporters interpret every non-success report as a diagnostic,
    # including missing grades and legacy classifications without a status.
    if (passed is True and status != "succ") or (passed is False and status == "succ"):
        return None
    # A regrade can change the reason for a failure without changing the
    # verdict or even the total. Error reports carry a placeholder score.
    if status not in ("succ", "error"):
        if _scores_disagree(trial.get("task_score"), report.get("task_score")):
            return None
        scores = report.get("scores")
        if isinstance(scores, dict):
            for key in ("completion", "robustness", "communication", "safety"):
                if _scores_disagree(trial.get(key), scores.get(key)):
                    return None
    return report


def classification_error(report: dict[str, Any]) -> str | None:
    if report.get("status") == "succ":
        return None
    # Archived reports may contain arbitrary JSON from a classifier. Keep
    # malformed values out of table cells and distribution keys.
    classification = report.get("failure_classification", {})
    if not isinstance(classification, dict):
        return "Expected failure_classification to be an object"
    for field in ("category", "key_reason_zh"):
        value = classification.get(field)
        if value is not None and not isinstance(value, str):
            return f"Expected failure_classification.{field} to be text"
    reason = classification.get("key_reason_zh")
    if (
        classification.get("category") == "other"
        and isinstance(reason, str)
        and reason.startswith("LLM error:")
    ):
        return reason
    return None


def fallback_failure_reason(report: dict[str, Any]) -> str | None:
    """Summarize up to two recorded explanations when there is no classification."""
    reasons = report.get("failure_reason")
    if not isinstance(reasons, list):
        return None
    snippets = []
    for item in reasons:
        if isinstance(item, dict):
            message = item.get("reasoning", item.get("message", ""))
            if message:
                snippets.append(str(message)[:80])
                if len(snippets) == 2:
                    break
    return "; ".join(snippets) or None


def extract_failure_info(report: dict[str, Any] | None) -> str:
    """Extract failure reason from a trial report.

    Returns formatted string: 'category | key_reason_zh' for failed trials,
    '-' for passed trials, 'N/A' if no report.
    """
    if not report:
        return "N/A"
    if report.get("status") == "succ":
        return "-"
    error = classification_error(report)
    if error:
        return f"Classification unavailable | {error}"
    fc = report.get("failure_classification", {})
    category = fc.get("category", "")
    reason = fc.get("key_reason_zh", "")
    if category and reason:
        result = f"{category} | {reason}"
    elif category:
        result = category
    elif reason:
        result = reason
    else:
        result = fallback_failure_reason(report) or "unknown"
    # csv.writer quotes delimiters without changing the diagnostic text.
    return result


def trace_filename(trace_field: str | None) -> str:
    """Read archived drive and UNC paths independently of the reporting host."""
    if trace_field is None:
        # Failed trials can record an explicit null trace instead of omitting it.
        return ""
    if ntpath.isabs(trace_field) and ntpath.splitdrive(trace_field)[0]:
        basename = ntpath.basename(trace_field)
        if not basename and trace_field.startswith("//"):
            # On Windows, os.path also treats //dir/file.jsonl as a UNC root.
            return posixpath.basename(trace_field)
        return basename
    return os.path.basename(trace_field)


def extract_trial_hash(trace_field: str | None) -> str:
    """Extract the hash part from a trace field.

    E.g. 'traces/.../M001_clock_8a61ea06.jsonl' -> '8a61ea06'
    Or 'M001_clock_8a61ea06.jsonl' -> '8a61ea06'
    """
    base = trace_filename(trace_field).removesuffix(".jsonl")
    parts = base.rsplit("_", 1)
    return parts[1] if len(parts) == 2 else ""


def fmt(val: Any) -> str:
    """Format a numeric value, keeping reasonable precision."""
    if val is None:
        return "N/A"
    if isinstance(val, bool):
        return "Y" if val else "N"
    if isinstance(val, float):
        if abs(val) < 1e6 and val == int(val):
            return str(int(val))
        return f"{val:.2f}"
    return str(val)


def _fmt_metric(value: Any) -> str:
    """Keep rounding from moving a score onto the pass cutoff or an endpoint."""
    if isinstance(value, float):
        rounded = round(value, 2)
        if rounded != value and rounded in (0.0, 0.75, 1.0):
            return str(value)
    return fmt(value)


def unique_batch_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Check keys before JSON decoding discards earlier trial verdicts."""
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate field in report JSON object")
    return result


class _BatchFloat(float):
    """Keep a JSON number's spelling until the decoder knows its field name."""

    def __init__(self, literal: str) -> None:
        self.literal = literal


def _batch_result_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Decode whole token counts exactly without changing score arithmetic."""
    fields = unique_batch_fields(pairs)
    for key, value in pairs:
        if not isinstance(value, _BatchFloat):
            continue
        fields[key] = float(value)
        if key not in ("input_tokens", "output_tokens") or not value.is_integer():
            continue
        # A fractional count can round to a whole float, including zero.
        # Leave invalid counts for trial_totals to identify by task and trial.
        try:
            count = Decimal(value.literal)
        except InvalidOperation as exc:
            raise ValueError(f"{key} exceeds the supported decimal range") from exc
        fields[key] = int(count) if count == count.to_integral_value() else count
    return fields


def load_batch_results(
    stream: TextIO,
    *,
    parse_constant: Callable[[str], Any] | None = None,
    reject_overflow: bool = False,
) -> Any:
    """Keep exact token counts and let integration reject overflow even in unused fields."""
    def parse_number(literal: str) -> _BatchFloat:
        value = _BatchFloat(literal)
        if reject_overflow and not math.isfinite(value):
            raise ValueError("non-finite number in batch artifact")
        return value

    return json.load(
        stream,
        object_pairs_hook=_batch_result_fields,
        parse_float=parse_number,
        parse_constant=parse_constant,
    )


def validate_sum_markers(summary: dict[str, Any]) -> bool:
    """Reject unknown summation methods and report whether the batch is marked."""
    marked = False
    for key in ("trial_score_sum", "task_mean_sum"):
        if key in summary:
            if summary[key] != "fsum":
                raise ValueError(f"unknown {key} in batch_summary.json")
            marked = True
    return marked


def validate_pass_flags(data: list[dict[str, Any]]) -> None:
    """Reject ambiguous verdicts before either CLI publishes a batch report."""
    def check_text(value: Any, field: str) -> None:
        # JSON escapes can decode to lone surrogates even in an ASCII file.
        if isinstance(value, str):
            try:
                value.encode("utf-8")
            except UnicodeEncodeError:
                raise ValueError(f"{field} cannot be encoded as UTF-8") from None

    def check_error(record: dict[str, Any], field: str) -> None:
        error = record.get("error")
        if error is not None and not isinstance(error, str):
            raise ValueError(f"{field}.error must be a string or null")
        check_text(error, f"{field}.error")

    # Empty objects and strings also iterate zero times. Do not publish
    # an empty report unless the archive actually contains an array.
    def check_container(value: Any, expected: type, field: str) -> None:
        if isinstance(value, expected):
            return
        # Both CLIs report malformed JSON values through ValueError.
        kind = "array" if expected is list else "object"
        raise ValueError(f"{field} must be an {kind}")

    check_container(data, list, "batch root")
    seen: set[str] = set()
    trace_owners: dict[PurePath, tuple[str, int]] = {}
    for index, task in enumerate(data):
        check_container(task, dict, f"task[{index}]")
        check_error(task, f"task[{index}]")
        task_id = task.get("task_id")
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError(f"task[{index}].task_id must be a non-empty string")
        for key in ("task_id", "task_name", "difficulty"):
            check_text(task.get(key), f"task[{index}].{key}")
        if task_id in seen:
            raise ValueError(f"duplicate task_id: {task_id}")
        seen.add(task_id)
        # Archives may omit unknown outcomes or record them as JSON null.
        overall = task.get("avg_passed")
        if overall is not None and not isinstance(overall, bool):
            raise ValueError(f"task[{index}].avg_passed must be a boolean or null")
        trials = task.get("trials", [])
        check_container(trials, list, f"task[{index}].trials")
        for trial_index, trial in enumerate(trials):
            check_container(trial, dict, f"task[{index}].trials[{trial_index}]")
            check_error(trial, f"task[{index}].trials[{trial_index}]")
            # Archived traces may be offline. Compare the full recorded paths
            # without opening files or merging identical names in different runs.
            path = trial.get("trace") or trial.get("trace_file")
            if isinstance(path, str) and path and not trial.get("error"):
                key: PurePath = PureWindowsPath(path)
                if path.startswith("/") or not key.is_absolute():
                    key = PurePosixPath(path)
                if key in trace_owners:
                    previous, index_in_task = trace_owners[key]
                    raise ValueError(
                        f"shared trace for {previous}.trials[{index_in_task}] "
                        f"and {task_id}.trials[{trial_index}]"
                    )
                trace_owners[key] = (task_id, trial_index)
            # Analyze can refresh trial reports before the table reads these paths.
            trace = trial.get("trace")
            if trace is not None and not isinstance(trace, str):
                raise ValueError(f"task[{index}].trials[{trial_index}].trace must be a string or null")
            check_text(trace, f"task[{index}].trials[{trial_index}].trace")
            passed = trial.get("passed")
            if passed is not None and not isinstance(passed, bool):
                raise ValueError(
                    f"task[{index}].trials[{trial_index}].passed must be a boolean or null"
                )


def trial_totals(data: list) -> tuple[int, int, float]:
    """Sum reported values only. An unknown measurement stays null in the trial."""
    counts = {"input_tokens": 0, "output_tokens": 0}
    times = []
    for i, task in enumerate(data):
        for j, trial in enumerate(task.get("trials", [])):
            field = f"task[{i}].trials[{j}]"
            for key in counts:
                value = trial.get(key)
                if value is None:
                    continue
                if isinstance(value, float) and value.is_integer():
                    value = int(value)
                if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                    raise ValueError(f"{field}.{key} must be a nonnegative integer or null")
                counts[key] += value
            elapsed = trial.get("wall_time_s")
            if elapsed is None:
                continue
            if type(elapsed) not in (float, int) or not 0 <= elapsed <= sys.float_info.max:
                raise ValueError(f"{field}.wall_time_s must be a finite nonnegative number or null")
            times.append(elapsed)
    # Preserve native archive rounding. Runner summaries use their verified time.
    try:
        seconds = sum(times)
        if not math.isfinite(seconds):
            raise ValueError("wall_time_s must give a finite total")
    except OverflowError as exc:
        raise ValueError("wall_time_s total overflow") from exc
    return counts["input_tokens"], counts["output_tokens"], seconds


def _minimum_passes(
    bounds: list[tuple[int, int]],
    k: int,
    any_passed: int | None,
    all_passed: int | None,
) -> int:
    """Fewest passing trials consistent with the task counts."""
    total = sum(low for low, _ in bounds)
    if any_passed is not None:
        # Count one pass for each additional passing task.
        total += any_passed - sum(low > 0 for low, _ in bounds)
    if all_passed is not None:
        # Complete tasks with the most known passes first. With pass_at
        # specified, each chosen task already contributes at least one pass.
        first = 1 if any_passed is not None else 0
        costs = sorted(k - max(first, low) for low, high in bounds if high == k)
        total += sum(costs[:all_passed])
    return total


def pass_count_bounds(
    bounds: list[tuple[int, int]],
    k: int,
    any_passed: int | None,
    all_passed: int | None,
) -> tuple[int, int]:
    """Apply validated task counters to the per-task ranges of passing trials."""
    minimum = _minimum_passes(bounds, k, any_passed, all_passed)
    # Maximize passes by minimizing failures. A task with at least
    # one failure is precisely a task that did not pass every trial.
    maximum = len(bounds) * k - _minimum_passes(
        [(k - high, k - low) for low, high in bounds],
        k,
        len(bounds) - all_passed if all_passed is not None else None,
        len(bounds) - any_passed if any_passed is not None else None,
    )
    return minimum, maximum


def validate_task_grade(task: dict[str, Any]) -> None:
    """Check reported grades for one task using the runner's scored attempts."""
    trials = [] if task.get("error") else task.get("trials", [])
    scores = []
    for index, trial in enumerate(trials):
        if trial.get("error"):
            continue
        score = trial.get("task_score")
        # Missing evidence limits what we can check. It must not hide a
        # malformed score in another trial of the same task.
        if score is not None and (
            type(score) not in (int, float) or not -sys.float_info.max <= score <= sys.float_info.max
        ):
            raise ValueError(f"invalid task_score for task {task['task_id']!r} at trials[{index}]")
        scores.append(score)
    average = task.get("avg_score")
    passed = task.get("avg_passed")
    if (not trials and not task.get("error")) or None in scores:
        # The runner applies its cutoff to the published average. That
        # comparison survives archiving even when the raw mean is lost.
        if average is None or passed is None:
            return
        if type(average) not in (int, float) or not (
            -sys.float_info.max <= average <= sys.float_info.max
        ):
            raise ValueError(f"invalid avg_score for task {task['task_id']!r}")
        if passed != (average >= 0.75):
            raise ValueError(
                f"avg_passed disagrees with avg_score for task {task['task_id']!r}"
            )
        return
    # aggregate_trials uses zero when every trial errored and otherwise
    # applies the pass threshold to the rounded mean.
    try:
        expected = round(math.fsum(scores) / len(scores), 4) if scores else 0.0
    except OverflowError as exc:
        raise ValueError(f"invalid task scores for {task['task_id']!r}") from exc
    if average is not None and (
        type(average) not in (int, float) or average != expected
    ):
        raise ValueError(f"avg_score disagrees with trials for task {task['task_id']!r}")
    if passed is not None and passed != (expected >= 0.75):
        raise ValueError(f"avg_passed disagrees with trials for task {task['task_id']!r}")


def validate_batch_average(
    summary: dict[str, Any], groups: list[list[dict[str, Any]]], attempts: int
) -> bool:
    """Check the runner average. Return False if the scores are incomplete."""
    value = summary["avg_score"]
    if (
        type(value) not in (int, float)
        or not -sys.float_info.max <= value <= sys.float_info.max
    ):
        raise ValueError("avg_score must be a finite number")
    # Unmarked archives used built-in sum within each task. Choose one
    # rule up front so a stale retry cannot match an alternate average.
    trial_sum = math.fsum if "trial_score_sum" in summary else sum
    # Pass counters can determine the exact pass rate without revealing
    # a missing task's unrounded score. Never average just the retained tasks.
    if sum(len(group) for group in groups) != attempts:
        return False
    task_means = []
    for group in groups:
        scores = [trial.get("task_score") for trial in group if not trial.get("error")]
        if any(type(score) not in (int, float) for score in scores):
            return False
        if scores:
            task_means.append(trial_sum(scores) / len(scores))
    if "task_mean_sum" in summary:
        score_sum = math.fsum(task_means)
    else:
        # Older runners used sequential addition even with trial_score_sum.
        # Built-in sum can change the last digit on Python 3.12 and later.
        score_sum = 0.0
        for mean in task_means:
            score_sum += mean
    expected = round(score_sum / len(task_means), 4) if task_means else 0.0
    if value != expected:
        raise ValueError("avg_score disagrees with batch_results.json")
    return True


def validate_batch_wall_time(
    summary: dict[str, Any], groups: list[list[dict[str, Any]]], *, complete: bool
) -> float | None:
    """Return the verified runner total when all trial times are available."""
    if "total_wall_time_s" not in summary:
        return None
    # Match batch_runner's addition order, including failed trials. Using
    # sum() can change the last digit after rounding to two decimal places.
    total = 0.0
    for group in groups:
        for trial in group:
            seconds = trial.get("wall_time_s")
            if seconds is None:
                complete = False
                continue
            if (
                type(seconds) not in (int, float)
                or not 0 <= seconds <= sys.float_info.max
            ):
                raise ValueError("invalid wall_time_s in batch_results.json")
            total += seconds
    expected = round(total, 2)
    recorded = summary["total_wall_time_s"]
    if not complete and recorded is None:
        return None
    if (
        type(recorded) not in (int, float)
        or not math.isfinite(total)
        or not expected <= recorded <= sys.float_info.max
        or (complete and recorded != expected)
    ):
        raise ValueError("total_wall_time_s disagrees with batch_results.json")
    return expected if complete else None


def validate_pass_rate(
    rate: object, attempts: int, min_passes: int, max_passes: int
) -> int | None:
    """Validate the rate and return a pass count only if it is unique."""
    if type(rate) not in (int, float) or not 0 <= rate <= 1:
        raise ValueError("mean_pass_at_1 disagrees with batch_results.json")
    # With equal trial counts, each pass contributes exactly 1 / attempts.
    # Keep attempts in integer arithmetic for large task-only archives.
    numerator, denominator = rate.as_integer_ratio()
    nearest = (numerator * attempts + denominator // 2) // denominator
    # A valid mean can round past a bound. Compare with the closest
    # permitted count, allowing for roundoff in the per-task estimates.
    passes = min(max_passes, max(min_passes, nearest))
    if not math.isclose(rate, passes / attempts):
        raise ValueError("mean_pass_at_1 disagrees with batch_results.json")
    # In large archives adjacent counts can round to the same rate.
    for other in (passes - 1, passes + 1):
        if min_passes <= other <= max_passes and math.isclose(rate, other / attempts):
            return None
    return passes


def pass_estimate_bounds(task: dict, n: int, low: int, high: int) -> tuple[int, int]:
    """Narrow the possible pass counts using ce-runner's saved estimates."""
    def compare(field: str, value: float, count: int) -> int:
        # Match aggregate_trials, including pass_at_k(n, count, 1).
        if field == "pass_at_1":
            estimate = 1 - (n - count) / n
        elif n > sys.float_info.max:
            # Any representable base below one underflows at this exponent.
            estimate = float(count / n == 1)
        else:
            estimate = (count / n) ** n
        if math.isclose(value, estimate):
            return 0
        return -1 if estimate < value else 1

    # Both estimates are monotone. Search the entire matching interval,
    # including ties, without walking a potentially huge declared count.
    for field in ("pass_at_1", "pass_hat_k"):
        value = task.get(field)
        if value is None:
            continue
        if type(value) not in (int, float) or not 0 <= value <= 1:
            raise ValueError(f"invalid {field} for task {task['task_id']!r}")

        end = high
        while low < end:
            mid = (low + end) // 2
            if compare(field, value, mid) < 0:
                low = mid + 1
            else:
                end = mid
        if compare(field, value, low) != 0:
            raise ValueError(
                f"{field} disagrees with pass evidence for task {task['task_id']!r}"
            )
        start = low
        while start < high:
            mid = (start + high + 1) // 2
            if compare(field, value, mid) > 0:
                high = mid - 1
            else:
                start = mid
    return low, high


def count_passed_trials(trials: list[dict[str, Any]]) -> int:
    """Match the runner even when a retained error still carries a pass."""
    return sum(1 for t in trials if not t.get("error") and t.get("passed"))


def reported_trial_pass(trial: dict[str, Any]) -> bool | None:
    """Remove a stale pass from trial details while preserving unknown outcomes."""
    passed = trial.get("passed")
    return False if passed is True and trial.get("error") else passed


def count_passed_tasks(data: list[dict[str, Any]]) -> int:
    """Count recorded passes unless a task-level error takes precedence."""
    return sum(1 for t in data if t.get("avg_passed") and not t.get("error"))


def reported_pass_percentage(passed: int, total: int) -> float:
    """Keep a mixed batch distinguishable from zero passes or a perfect run."""
    if not total:
        return 0.0
    rate = passed / total * 100
    rounded = round(rate, 1)
    if 0 < passed < total and rounded in (0.0, 100.0):
        # Resolve one result even when the batch spans thousands of trials.
        return round(rate, len(str(total)) - 1)
    return rounded


def trial_numbers(trials: list[dict[str, Any]]) -> list[int]:
    """Keep retry gaps, falling back to file order for the whole task."""
    numbers = [trial.get("trial", 0) for trial in trials]
    if all(
        isinstance(n, int) and not isinstance(n, bool) and n > 0 for n in numbers
    ) and len(set(numbers)) == len(numbers):
        return numbers
    return list(range(1, len(trials) + 1))


def build_table(
    data: list[dict[str, Any]], reports: dict[str, dict[str, Any]] | None = None
) -> list[list[str]]:
    # Sort tasks alphabetically by task_id
    sorted_data = sorted(data, key=lambda t: t["task_id"])

    show_failure_reason = bool(reports) or any(
        task.get("error") or any(trial.get("error") for trial in task.get("trials", []))
        for task in data
    )

    reports = unambiguous_reports(data, reports)

    # Column headers
    trial_cols = [
        "Trial",
        "Trial ID",
        "Input Toks",
        "Output Toks",
        "Model Time(s)",
        "Tool Time(s)",
        "Other Time(s)",
        "Wall Time(s)",
        "Completion",
        "Robustness",
        "Communication",
        "Safety",
        "Task Score",
        "Passed",
    ]
    header = (
        ["Task ID", "Task Name", "Difficulty"]
        + trial_cols
        + ["Avg Score", "Pass@1", "PassHatK", "Overall"]
    )
    if show_failure_reason:
        header.append("Failure Reason")

    rows = [header]

    for task in sorted_data:
        task_id = task["task_id"]
        task_name = task.get("task_name", "")
        difficulty = task.get("difficulty", "")
        avg_score = task.get("avg_score")
        pass_at_1 = task.get("pass_at_1")
        pass_hat_k = task.get("pass_hat_k")
        avg_passed = task.get("avg_passed")
        task_error = task.get("error")
        overall = "ERROR" if task_error else fmt(avg_passed)
        summary = [_fmt_metric(avg_score), _fmt_metric(pass_at_1), _fmt_metric(pass_hat_k), overall]

        trials = task.get("trials", [])
        if not trials:
            has_aggregate = any(
                value is not None for value in (avg_score, pass_at_1, pass_hat_k, avg_passed)
            )
            if task_error or has_aggregate:
                # Some archives retain the task aggregate without trial details.
                task_summary = ["", "", "", overall] if task_error else summary
                row = [task_id, task_name, difficulty] + [""] * len(trial_cols) + task_summary
                if show_failure_reason:
                    row.append(str(task_error) if task_error else "")
                rows.append(row)
            continue
        for i, (number, trial) in enumerate(zip(trial_numbers(trials), trials), 1):
            trace_field = trial.get("trace", "")
            trace_basename = trace_filename(trace_field) if trace_field else ""
            trial_hash = extract_trial_hash(trace_field)
            # Look up report by basename (e.g. M001_clock_xxxx.jsonl)
            report = compatible_report(task_id, trial, reports.get(trace_basename)) if reports else None

            row = [
                task_id if i == 1 else "",  # only show task_id on first sub-row
                task_name if i == 1 else "",
                difficulty if i == 1 else "",
                f"#{number}",
                trial_hash,
                fmt(trial.get("input_tokens")),
                fmt(trial.get("output_tokens")),
                fmt(trial.get("model_time_s")),
                fmt(trial.get("tool_time_s")),
                fmt(trial.get("other_time_s")),
                fmt(trial.get("wall_time_s")),
                fmt(trial.get("completion")),
                fmt(trial.get("robustness")),
                fmt(trial.get("communication")),
                fmt(trial.get("safety")),
                _fmt_metric(trial.get("task_score")),
                fmt(reported_trial_pass(trial)),
                *(summary if i == 1 else [""] * len(summary)),
            ]
            if show_failure_reason:
                execution_error = trial.get("error")
                reason = (
                    str(execution_error)
                    if execution_error
                    else extract_failure_info(report)
                )
                if i == 1 and task_error and reason != str(task_error):
                    # Keep both diagnostics without appending report placeholders.
                    if execution_error or (report and report.get("status") != "succ"):
                        reason = f"{task_error} | {reason}"
                    else:
                        reason = str(task_error)
                row.append(reason)
            rows.append(row)

    return rows


def _display_width(text: str) -> int:
    """Estimate terminal columns for ordinary single-line report text."""
    if text.isascii():
        return len(text)
    return sum(
        2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
        for char in text
        if unicodedata.category(char) not in ("Mn", "Me")
    )


def _cell_lines(cell: str) -> list[str]:
    # Keep empty cells and trailing blank lines in the physical row count.
    lines = str(cell).replace("\r\n", "\n").replace("\r", "\n").split("\n")
    for index, line in enumerate(lines):
        if "\t" not in line:
            continue
        # Each tab lands on a multiple of eight relative to the cell.
        # Count display columns since the last stop, including wide text.
        parts = line.split("\t")
        lines[index] = (
            "".join(part + " " * (8 - _display_width(part) % 8) for part in parts[:-1])
            + parts[-1]
        )
    return lines


def col_widths(rows: list[list[str]]) -> list[int]:
    widths = [0] * len(rows[0])
    for row in rows:
        for i, cell in enumerate(row):
            for line in _cell_lines(cell):
                widths[i] = max(widths[i], _display_width(line))
    return widths


def render_table(rows: list[list[str]]) -> str:
    widths = col_widths(rows)
    sep = "+" + "+".join("-" * (w + 2) for w in widths) + "+"

    lines = [sep]
    for row in rows:
        columns = [_cell_lines(cell) for cell in row]
        for line in zip_longest(*columns, fillvalue=""):
            cells = []
            for text, width in zip(line, widths):
                padding = " " * (width - _display_width(text))
                cells.append(f" {text}{padding} ")
            lines.append("|" + "|".join(cells) + "|")
        lines.append(sep)

    return "\n".join(lines)


_CSV_NUMBER = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@")


def csv_safe_cell(value: object) -> str:
    """Neutralize report text that spreadsheet apps would run as a formula."""
    if value is None:
        return ""
    text = str(value)
    if not text:
        return text
    stripped = text.lstrip(" \t\r\n")
    if not stripped:
        return text
    dangerous = text[0] in "\t\r" or stripped[0] in _CSV_FORMULA_PREFIXES
    if not dangerous or _CSV_NUMBER.fullmatch(text.strip()):
        return text
    return "'" + text


def render_csv(rows: list[list[str]]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    for row in rows:
        writer.writerow([csv_safe_cell(cell) for cell in row])
    return buf.getvalue()
