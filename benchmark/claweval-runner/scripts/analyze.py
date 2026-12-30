#!/usr/bin/env python3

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

"""One-click analysis: generate trial reports + summary table from a trace directory.

Workflow:
  1. Read batch_results.json from the trace directory
  2. Generate per-trial LLM failure reports (if not already present)
  3. Produce summary tables in both TXT and CSV formats
  4. Save everything under results/<trace-name>/

Usage:
    # Minimal: uses config YAML for judge model, latest trace dir
    python scripts/analyze.py --config claw-eval/config_general.yaml

    # Specify trace and output explicitly
    python scripts/analyze.py \
        --trace-dir claw-eval/traces/qwen3.6-plus_26-04-24-09-36 \
        --output-dir results/

    # Override judge model
    python scripts/analyze.py \
        --trace-dir claw-eval/traces/qwen3.6-plus_26-04-24-09-36 \
        --output-dir results/ \
        --judge-model qwen-plus --judge-api-key sk-xxx
"""

import argparse
import hashlib
import json
import math
import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path

from generate_trial_reports import _valid_classification, parse_classification
from report_formatting import (
    build_table as build_summary_table,
    classification_error,
    compatible_report,
    count_passed_tasks,
    count_passed_trials,
    extract_failure_info as extract_failure_info,
    extract_trial_hash as extract_trial_hash,
    fallback_failure_reason,
    fmt as fmt,
    index_trial_report,
    pass_count_bounds,
    render_csv as render_csv,
    render_table as render_table,
    reported_pass_percentage,
    reported_trial_pass,
    same_report_value,
    trace_filename as archived_trace_filename,
    trial_numbers,
    trial_totals as _trial_totals,
    unique_batch_fields,
    validate_pass_flags,
    validate_pass_rate,
)

from report_paths import (
    ExportBusyError,
    check_report_inputs,
    expand_report_path,
    find_latest_batch_dir,
    has_control_chars,
    report_fs_path,
    report_path_text,
    reserve_export_directory,
    trial_report_path,
    validate_dir_target,
    validate_file_target,
)
from generate_trial_reports import (
    build_failure_prompt,
    infer_failure_reason,
    write_report_atomically,
)

try:
    import yaml
    from generate_trial_reports import _finite_number, _scores
    from report_evidence import (
        InvalidTrialEvidence,
        grading_error,
        index_report_tasks,
        load_grading_result,
        load_task_info,
        resolve_task_id,
    )
except ImportError:
    print("Error: pyyaml is required. Install with: pip install pyyaml", file=sys.stderr)
    sys.exit(1)

try:
    from openai import OpenAI
except ImportError:
    print("Error: openai is required. Install with: pip install openai", file=sys.stderr)
    sys.exit(1)

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_DIR = SCRIPT_DIR.parent

sys.path.insert(0, str(SCRIPT_DIR))
from report_configuration import resolve_report_configuration  # noqa: E402

# ── Config loading ──────────────────────────────────────────────────────────


def load_config(config_path: str | None, cli_args: argparse.Namespace) -> dict:
    """Resolve report settings using the shared configuration precedence."""
    return resolve_report_configuration(
        config_path,
        repository_dir=REPO_DIR,
        trace_dir=cli_args.trace_dir,
        tasks_dir=cli_args.tasks_dir,
        judge_model=cli_args.judge_model,
        judge_base_url=cli_args.judge_base_url,
        judge_api_key=cli_args.judge_api_key,
    )


# ── Trial report generation ─────────────────────────────────────────────────

def llm_classify_failure(task_info: dict, grading: dict, trace_end: dict,
                         api_key: str, base_url: str, model_id: str) -> dict:
    prompt = build_failure_prompt(task_info, grading, trace_end)
    try:
        client = OpenAI(api_key=api_key, base_url=base_url)
        resp = client.chat.completions.create(
            model=model_id,
            messages=[{"role": "user", "content": prompt}],
            temperature=0,
            max_tokens=256,
        )
        text = resp.choices[0].message.content.strip()
        return parse_classification(text)
    except Exception as e:
        return {"category": "other", "key_reason_zh": f"LLM error: {str(e)[:100]}"}


def _trial_files(directory: Path):
    """Match the standalone reporter, including for offline archives."""
    return (
        path for path in directory.glob("*.jsonl")
        if not path.name.startswith(".") and path.is_file()
    )


def _report_metadata(task: dict) -> dict:
    """Keep YAML-only objects out of both the cache key and the report."""
    metadata = {}
    for key, value in task.items():
        if key in ("task_name", "category", "judge_rubric") and not isinstance(value, str):
            value = ""
        try:
            json.dumps(value, sort_keys=True, allow_nan=False)
        except (TypeError, ValueError, RecursionError):
            value = []
        metadata[key] = value
    return metadata


def generate_reports(trace_dir: str, tasks_dir: str, report_dir: str,
                     judge_api_key: str, judge_base_url: str, judge_model_id: str,
                     *, trace_files: list[Path] | None = None):
    """Generate per-trial JSON reports. Returns count of processed files."""
    if trace_files is None:
        trace_files = sorted(_trial_files(Path(trace_dir)))
    if not trace_files:
        print(f"No .jsonl trace files found in: {trace_dir}", file=sys.stderr)
        return 0

    os.makedirs(report_dir, exist_ok=True)

    totals = {"succ": 0, "fail": 0, "error": 0}

    def record_outcome(index: int, status: str) -> None:
        totals[status] += 1
        if index % 20 == 0 or index == len(trace_files):
            print(
                f"  [{index}/{len(trace_files)}] succ={totals['succ']}, "
                f"fail={totals['fail']}, err={totals['error']}"
            )

    task_info_by_id = index_report_tasks(tasks_dir, {resolve_task_id(os.path.basename(p)) for p in trace_files})
    for i, trace_path in enumerate(trace_files, 1):
        trace_filename = os.path.basename(trace_path)
        task_id = resolve_task_id(trace_filename)
        task_info = _report_metadata(
            load_task_info(task_id, tasks_dir, selected=task_info_by_id)
        )
        try:
            grading, trace_end = load_grading_result(trace_path)
        except InvalidTrialEvidence as exc:
            grading = trace_end = None
            error = str(exc)
        else:
            error = grading_error(grading, task_id)

        # Regrading rewrites a trace in place. Only the inputs used to build
        # this report, including the judge selection, authorize cache reuse.
        evidence = [task_info, grading, trace_end, judge_base_url, judge_model_id]
        if not error and not grading["passed"] and task_info.get("primary_dimensions"):
            # Older reports listed every low score as a possible cause.
            evidence.append("primary-dimensions-v1")
        # Match standalone reports. Rebuild legacy entries only where
        # the score projection has changed, without retrying healthy trials.
        scores = _scores(grading.get("scores")) if not error else {}
        task_score = grading.get("task_score", 0) if not error else 0
        legacy_key = None
        if not error and (
            not _finite_number(task_score) or scores != grading.get("scores", {})
        ):
            legacy_key = hashlib.sha256(
                json.dumps(evidence, sort_keys=True).encode()
            ).hexdigest()
            evidence.append("finite-scores-v1")
        cache_key = hashlib.sha256(
            json.dumps(evidence, sort_keys=True).encode()
        ).hexdigest()
        out_path = trial_report_path(Path(report_dir), trace_path)
        trial_id = trace_filename.removesuffix(".jsonl").rsplit("_", 1)[-1]
        projected_score = task_score if _finite_number(task_score) else 0
        # Reasons come from the grade. A valid cached classification does
        # not establish that the saved explanation still matches it.
        reasons = None
        task_name = task_info.get("task_name", "")
        failure_metadata = {}
        if not error and not grading["passed"]:
            reasons = infer_failure_reason(grading, scores, task_info.get("primary_dimensions"))
            failure_metadata = {
                "task_scoring_components": task_info.get("scoring_components", []),
                "task_judge_rubric": task_info.get("judge_rubric", "")[:500],
                "task_primary_dimensions": task_info.get("primary_dimensions", []),
            }
        migrated_classification = None
        if not error and out_path.is_file():
            try:
                cached = json.loads(
                    out_path.read_text(encoding="utf-8-sig"),
                    object_pairs_hook=unique_batch_fields,
                )
            except RecursionError as exc:
                print(f"Skipping {report_path_text(out_path)}: {exc}", file=sys.stderr)
                cached = None
            except (ValueError, UnicodeError):
                cached = None
            if isinstance(cached, dict) and cached.get("trace_file") == trace_filename:
                classification = cached.get("failure_classification", {})
                if (
                    cached.get("evidence_sha256") == cache_key
                    and cached.get("status") == ("succ" if grading["passed"] else "fail")
                    and (grading["passed"] or _valid_classification(classification))
                ):
                    # The digest describes the inputs, not the saved report.
                    # A passing report should carry no failure reasons.
                    reasons_match = (
                        "failure_reason" not in cached
                        if grading["passed"]
                        else same_report_value(cached.get("failure_reason"), reasons)
                    )
                    if (
                        reasons_match
                        and cached.get("task_id") == task_id
                        and cached.get("task_name") == task_name
                        and all(
                            same_report_value(cached.get(key), value)
                            for key, value in failure_metadata.items()
                        )
                        and cached.get("trial_id") == trial_id
                        and _finite_number(cached.get("task_score"))
                        and cached["task_score"] == projected_score
                        and cached.get("scores") == scores
                        and all(_finite_number(v) for v in cached["scores"].values())
                    ):
                        record_outcome(i, cached["status"])
                        continue
                    migrated_classification = classification
                if (
                    legacy_key is not None
                    and cached.get("evidence_sha256") == legacy_key
                    and not grading["passed"]
                    and cached.get("status") == "fail"
                    and _valid_classification(classification)
                ):
                    migrated_classification = classification

        if error:
            grading = None
        passed = grading.get("passed", False) if grading else False
        report = {
            "trace_file": trace_filename,
            "evidence_sha256": cache_key,
            "task_id": task_id,
            "task_name": task_name,
            "trial_id": trial_id,
            "status": "succ" if passed else "fail",
            "task_score": projected_score,
            "scores": scores,
        }

        if error:
            report["status"] = "error"
            report["failure_reason"] = [{"message": error}]
        elif not passed:
            report["failure_reason"] = reasons
            report.update(failure_metadata)
            if trace_end:
                report["total_turns"] = trace_end.get("total_turns")
                report["wall_time_s"] = trace_end.get("wall_time_s")
            if migrated_classification is None:
                migrated_classification = llm_classify_failure(
                    task_info, grading, trace_end,
                    judge_api_key, judge_base_url, judge_model_id,
                )
            report["failure_classification"] = migrated_classification

        write_report_atomically(report, out_path)

        record_outcome(i, report["status"])

    print(f"Reports generated: {report_path_text(report_dir)}")
    return len(trace_files)


# ── Summary table ───────────────────────────────────────────────────────────

def load_reports(report_dir: str) -> dict:
    reports = {}
    conflicts: set[str] = set()
    rd = Path(report_dir)
    if not rd.is_dir():
        return reports
    for rp in rd.glob("*.json"):
        try:
            with open(rp, encoding="utf-8-sig") as f:
                report = json.load(f, object_pairs_hook=unique_batch_fields)
            if not isinstance(report, dict):
                continue
            if "trace_file" not in report:
                continue
            trace_file = report["trace_file"]
            if not isinstance(trace_file, str) or not trace_file.strip():
                print(f"Skipping {rp}: invalid trace_file", file=sys.stderr)
                continue
            index_trial_report(reports, conflicts, trace_file, report)
        except (json.JSONDecodeError, KeyError):
            continue
        except (OSError, ValueError, RecursionError) as error:
            print(f"Skipping {rp}: {error}", file=sys.stderr)
            continue
    return reports


def _check_task_grades(data: list) -> None:
    """A correct batch mean can conceal grades attached to the wrong tasks."""
    for task in data:
        trials = task.get("trials") or []
        if not trials and not task.get("error"):
            continue
        # The summary already fixes the row count. A repeated pass can
        # still hide a missing trial when both scores are identical.
        if any("trial" in trial for trial in trials):
            seen = set()
            for trial in trials:
                number = trial.get("trial")
                if (
                    type(number) is not int
                    or not 1 <= number <= len(trials)
                    or number in seen
                ):
                    raise ValueError(
                        f"invalid or repeated trial {number!r} for task {task['task_id']!r}"
                    )
                seen.add(number)
        # A single timeout counts toward the batch's errored total, but
        # aggregate_trials marks the task itself only if every attempt failed.
        if "error" in task:
            # A missing field leaves that attempt unknown. One explicit
            # non-error still rules out an error on every attempt.
            if task["error"]:
                conflict = any("error" in t and not t["error"] for t in trials)
            else:
                conflict = all(t.get("error") for t in trials)
            if conflict:
                raise ValueError(
                    f"error disagrees with trials for task {task['task_id']!r}"
                )
        scores = [trial.get("task_score") for trial in trials if not trial.get("error")]
        if any(type(score) not in (int, float) for score in scores):
            continue  # Other tasks may still have complete evidence.
        # aggregate_trials uses zero when every trial errored and otherwise
        # applies the pass threshold to the rounded mean.
        try:
            expected = round(math.fsum(scores) / len(scores), 4) if scores else 0.0
        except OverflowError as exc:
            raise ValueError(f"invalid task scores for {task['task_id']!r}") from exc
        average = task.get("avg_score")
        if average is not None and (
            type(average) not in (int, float) or average != expected
        ):
            raise ValueError(f"avg_score disagrees with trials for task {task['task_id']!r}")
        passed = task.get("avg_passed")
        if passed is not None and passed != (expected >= 0.75):
            raise ValueError(f"avg_passed disagrees with trials for task {task['task_id']!r}")


def _check_runner_means(
    summary: dict, groups: list, min_passes: int, max_passes: int, attempts: int,
    *, implied_min: int | None = None, implied_max: int | None = None, archived_error_attempts: int = 0,
) -> None:
    """Check the recorded rate against known trials even in a partial archive."""
    # A runner's score depends on numeric trial scores, not pass flags.
    # Older and native archives can use different score denominators.
    marked = "trial_score_sum" in summary or "task_mean_sum" in summary
    if marked and "avg_score" in summary:
        # All-error tasks contribute attempts to the pass rate but no score.
        _check_batch_average(summary, groups, attempts - archived_error_attempts)
    if "mean_pass_at_1" not in summary:
        return
    if implied_min is not None:
        min_passes = max(min_passes, implied_min)
    if implied_max is not None:
        max_passes = min(max_passes, implied_max)
    validate_pass_rate(summary["mean_pass_at_1"], attempts, min_passes, max_passes)

    if not marked and min_passes == max_passes and "avg_score" in summary:
        _check_batch_average(summary, groups, attempts)


def _check_batch_average(summary: dict, groups: list, attempts: int) -> None:
    """Reconstruct the unrounded task means only if all scores survive."""
    if not _finite_number(summary["avg_score"]):
        raise ValueError("avg_score must be a finite number")
    # Unmarked archives used built-in sum within each task. Choose one
    # rule up front so a stale retry cannot match an alternate average.
    trial_sum = math.fsum if "trial_score_sum" in summary else sum
    # Pass counters can determine the exact pass rate without revealing
    # a missing task's unrounded score. Never average just the retained tasks.
    if sum(len(group) for group in groups) != attempts:
        return
    task_means = []
    for group in groups:
        scores = [trial.get("task_score") for trial in group if not trial.get("error")]
        if any(type(score) not in (int, float) for score in scores):
            return  # A partial archive cannot establish the score.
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
    if summary["avg_score"] != expected:
        raise ValueError("avg_score disagrees with batch_results.json")


def _check_runner_wall_time(summary: dict, groups: list, *, complete: bool) -> float | None:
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


def _task_pass_bounds(task: dict, n: int, *, check_estimates: bool) -> tuple[int, int]:
    """Count the passes compatible with this task's verdicts and estimates."""
    trials = task.get("trials") or []
    low = count_passed_trials(trials)
    high = n - sum(bool(t.get("error")) or t.get("passed") is False for t in trials)
    if not check_estimates:
        return low, high
    if not trials and task.get("error"):
        # The runner sets a task error only when every attempt errored.
        high = 0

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


def _missing_trial_bounds(
    bounds: list[tuple[int, int]], k: int, extra_errored: int
) -> list[tuple[int, int]]:
    """Bound archived tasks, reserving one non-passing attempt per errored task."""
    if not extra_errored:
        return bounds
    # Use tasks already known to have a non-pass first. Among the rest,
    # preserve the strongest candidates for an all-pass result.
    bounds.sort(key=lambda pair: (pair[1], pair[0]))
    for index in range(extra_errored):
        low, high = bounds[index]
        if low == k:
            raise ValueError("errored disagrees with retained pass estimates")
        bounds[index] = (low, min(high, k - 1))
    return bounds


def _with_inferred_trial_errors(task: dict) -> dict:
    """Use the runner's all-attempts error only for summary validation."""
    trials = task.get("trials") or []
    if not task.get("error") or all("error" in trial for trial in trials):
        return task
    # The report would still show a pass if its trial has no recorded error.
    if count_passed_trials(trials):
        raise ValueError(f"error disagrees with trials for task {task['task_id']!r}")
    # Keep explicit null and empty errors for the contradiction check. Never
    # copy the task's diagnostic into the original rows used for reporting.
    return {
        **task,
        "trials": [
            trial if "error" in trial else dict(trial, error=task["error"])
            for trial in trials
        ],
    }


def checked_batch_summary(path: Path, data: list) -> tuple[bytes | None, float | None]:
    """Return the checked summary bytes and the verified wall time, if known."""
    try:
        payload = path.read_bytes()
    except FileNotFoundError:
        return None, None
    summary = json.loads(payload, object_pairs_hook=unique_batch_fields)
    if not isinstance(summary, dict):
        raise ValueError("expected a JSON object")

    def check(key: str, minimum: int, maximum: int | None = None) -> None:
        if key not in summary:
            return
        if maximum is None:
            maximum = minimum
        value = summary[key]
        if type(value) is not int or not minimum <= value <= maximum:
            raise ValueError(f"{key} disagrees with batch_results.json")

    check("tasks", len(data))
    check("total_tasks", len(data))
    check_estimates = summary.get("trial_score_sum") == "fsum"
    if check_estimates and "trials_per_task" in summary:
        data = [_with_inferred_trial_errors(task) for task in data]

    # A legacy worker failure can have no trials. It cannot erase the
    # lower bound established by other tasks or prove an exact total.
    groups = [task["trials"] for task in data if task.get("trials")]
    errors = sum(any(t.get("error") for t in group) for group in groups)
    missing = len(data) - len(groups)
    reported_errored = summary.get("errored")

    verified_time = None
    k = summary.get("trials_per_task")
    if "trials_per_task" in summary:
        if type(k) is not int or k <= 0:
            raise ValueError("trials_per_task must be a positive integer")
        # Markers select the runner checks even when the batch omits avg_score.
        for marker in ("trial_score_sum", "task_mean_sum"):
            if marker in summary and summary[marker] != "fsum":
                raise ValueError(f"unknown {marker} in batch_summary.json")
        if any(len(group) != k for group in groups):
            raise ValueError("trials_per_task disagrees with batch_results.json")
        marked = check_estimates or summary.get("task_mean_sum") == "fsum"
        if check_estimates:
            _check_task_grades(data)
        observed, archived = [], []
        archived_errors = 0
        for task in data:
            bounds_for_task = _task_pass_bounds(task, k, check_estimates=check_estimates)
            # Only tasks whose error status is unknown can absorb additional
            # errors. For a single attempt even a cleared task error is decisive.
            if not task.get("trials") and check_estimates and task.get("error"):
                archived_errors += 1
                observed.append(bounds_for_task)
            elif task.get("trials") or (check_estimates and k == 1 and "error" in task):
                observed.append(bounds_for_task)
            else:
                archived.append(bounds_for_task)
        errors += archived_errors
        check("errored", errors, errors + len(archived))
        extra_errored = reported_errored - errors if reported_errored is not None else 0
        bounds = observed + _missing_trial_bounds(archived, k, extra_errored)
        minimum = [low for low, _ in bounds]
        maximum = [high for _, high in bounds]
        pass_at_key = f"pass_at_{k}"
        pass_hat_key = f"pass_hat_{k}"
        check(
            pass_at_key,
            sum(n > 0 for n in minimum),
            sum(n > 0 for n in maximum),
        )
        check(pass_hat_key, minimum.count(k), maximum.count(k))
        implied_min = implied_max = None
        any_passed = summary.get(pass_at_key)
        all_passed = summary.get(pass_hat_key)
        if any_passed is not None and all_passed is not None:
            if all_passed > any_passed:
                raise ValueError(f"{pass_hat_key} exceeds {pass_at_key}")
            # A task with both a pass and a failure can only count toward pass_at.
            mixed = sum(
                low > 0 and high < k for low, high in zip(minimum, maximum, strict=True)
            )
            if mixed > any_passed - all_passed or (k == 1 and any_passed != all_passed):
                raise ValueError(
                    f"{pass_at_key} and {pass_hat_key} disagree with batch_results.json"
                )
        if any_passed is not None or all_passed is not None:
            implied_min, implied_max = pass_count_bounds(
                bounds, k, any_passed, all_passed
            )
        if len(data):
            _check_runner_means(
                summary, groups, sum(minimum), sum(maximum),
                len(data) * k, implied_min=implied_min, implied_max=implied_max,
                archived_error_attempts=archived_errors * k,
            )
        elif marked:
            # An empty runner batch has no denominator. Leave native archives alone.
            if summary.get("mean_pass_at_1") is not None:
                raise ValueError("mean_pass_at_1 must be null for an empty batch")
            if "avg_score" in summary:
                _check_batch_average(summary, groups, 0)
        # Unmarked native archives without a pass rate can store unrounded totals.
        if marked or (data and "mean_pass_at_1" in summary):
            verified_time = _check_runner_wall_time(summary, groups, complete=not missing)
    else:
        check("errored", errors, errors + missing)
    return payload, verified_time


def _report_trial_counts(data: list, summary_bytes: bytes | None) -> tuple[int, int]:
    """Use exact task counts without filling in individual trial verdicts."""
    # Use the checked snapshot even if the batch has since resumed.
    summary = json.loads(summary_bytes) if summary_bytes is not None else {}
    k = summary.get("trials_per_task") if summary.get("trial_score_sum") == "fsum" else None
    total = passed = 0
    for task in data:
        trials = task.get("trials", [])
        if k is not None and (not trials or any(t.get("passed") is None for t in trials)):
            low, high = _task_pass_bounds(task, k, check_estimates=True)
            if low == high:
                total += k
                passed += low
                continue
        total += len(trials)
        passed += count_passed_trials(trials)
    return total, passed


def build_structured_data(
    data: list, reports: dict, trace_name: str, *, verified_time: float | None = None,
    totals: tuple[int, int, float] | None = None,
    summary_bytes: bytes | None = None,
) -> dict:
    """Build structured JSON for AI consumption."""
    sorted_data = sorted(data, key=lambda t: t["task_id"])

    total_tasks = len(data)
    passed_tasks = count_passed_tasks(data)
    total_trials, passed_trials = _report_trial_counts(data, summary_bytes)

    total_input, total_output, total_time = totals if totals is not None else _trial_totals(data)
    if verified_time is not None:
        total_time = verified_time

    # Build task list
    tasks = []
    failure_dist = {}

    for task in sorted_data:
        task_entry = {
            "task_id": task["task_id"],
            "task_name": task.get("task_name", ""),
            "difficulty": task.get("difficulty", ""),
            "avg_score": task.get("avg_score"),
            "pass_at_1": task.get("pass_at_1"),
            "pass_hat_k": task.get("pass_hat_k"),
            "overall_passed": None if task.get("error") else task.get("avg_passed"),
            "trials": [],
        }

        if task.get("error"):
            task_entry["error"] = task["error"]

        trials = task.get("trials", [])
        for number, trial in zip(trial_numbers(trials), trials):
            trace_field = trial.get("trace", "")
            trace_basename = archived_trace_filename(trace_field)
            trial_hash = extract_trial_hash(trace_field)
            report = compatible_report(task["task_id"], trial, reports.get(trace_basename)) if reports else None

            trial_entry = {
                "trial": number,
                "trial_id": trial_hash,
                "input_tokens": trial.get("input_tokens"),
                "output_tokens": trial.get("output_tokens"),
                "model_time_s": trial.get("model_time_s"),
                "tool_time_s": trial.get("tool_time_s"),
                "other_time_s": trial.get("other_time_s"),
                "wall_time_s": trial.get("wall_time_s"),
                "completion": trial.get("completion"),
                "robustness": trial.get("robustness"),
                "communication": trial.get("communication"),
                "safety": trial.get("safety"),
                "task_score": trial.get("task_score"),
                "passed": reported_trial_pass(trial),
            }

            if trial.get("error"):
                trial_entry["error"] = trial["error"]

            if report and (error := classification_error(report)):
                trial_entry["classification_error"] = error
            elif report and report.get("status") != "succ":
                fc = report.get("failure_classification", {})
                cat = fc.get("category", "")
                reason = fc.get("key_reason_zh", "")
                if not cat and not reason:
                    reason = fallback_failure_reason(report)
                if cat:
                    trial_entry["failure_category"] = cat
                    failure_dist[cat] = failure_dist.get(cat, 0) + 1
                if reason:
                    trial_entry["failure_reason"] = reason
            elif report and report.get("status") == "succ":
                trial_entry["failure_category"] = None
                trial_entry["failure_reason"] = None

            task_entry["trials"].append(trial_entry)

        tasks.append(task_entry)

    return {
        "trace_name": trace_name,
        "summary": {
            "total_tasks": total_tasks,
            "passed_tasks": passed_tasks,
            "pass_rate": reported_pass_percentage(passed_tasks, total_tasks),
            "total_trials": total_trials,
            "passed_trials": passed_trials,
            "trial_pass_rate": reported_pass_percentage(passed_trials, total_trials),
            "total_input_tokens": total_input,
            "total_output_tokens": total_output,
            "total_tokens": total_input + total_output,
            "total_time_s": round(total_time, 2),
        },
        "tasks": tasks,
        "failure_distribution": dict(sorted(failure_dist.items(), key=lambda x: -x[1])),
    }


def _cleanup_export_dir(path: Path) -> None:
    """Report leftover files without changing the export or recovery result."""
    try:
        shutil.rmtree(path)
    except OSError as error:
        print(f"Warning: could not clean up {path}: {error}", file=sys.stderr)


def _publish_aggregates(stage: Path, targets: list[Path]) -> None:
    """Replace completed files, undoing earlier replacements on I/O errors."""
    backup = Path(tempfile.mkdtemp(prefix=".report-backup-", dir=stage.parent))
    saved = {}
    published = []
    failures = []
    try:
        # The last replacement either fails without changing its destination
        # or completes the set. This also keeps the optional summary copy out
        # of the backup reads. Only the prechecked reports need saving.
        for target in targets[:-1]:
            try:
                target.lstat()
            except FileNotFoundError:
                continue
            saved[target] = backup / target.name
            shutil.copy2(target, saved[target], follow_symlinks=False)

        for target in targets:
            (stage / target.name).replace(target)
            published.append(target)
    except OSError as error:
        for target in reversed(published):
            try:
                if target in saved:
                    saved[target].replace(target)
                else:
                    target.unlink(missing_ok=True)
            except OSError as restore_error:
                failures.append(f"{target.name}: {restore_error}")
        if failures:
            raise OSError(
                f"{error}. Rollback failed for {', '.join(failures)}. "
                f"Backups retained at {backup}"
            ) from error
        raise
    finally:
        if not failures:
            _cleanup_export_dir(backup)


# ── Main orchestration ──────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="One-click analysis: generate trial reports + summary table from trace directory.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Use config YAML for judge settings, latest trace dir
  python scripts/analyze.py --config claw-eval/config_general.yaml

  # Specify trace and output dirs
  python scripts/analyze.py \\
      --trace-dir claw-eval/traces/qwen3.6-plus_26-04-24-09-36 \\
      --output-dir results/

  # Override judge model
  python scripts/analyze.py \\
      --trace-dir claw-eval/traces/qwen3.6-plus_26-04-24-09-36 \\
      --output-dir results/ \\
      --judge-model qwen-plus --judge-api-key sk-xxx
        """,
    )
    parser.add_argument("--config", "-c", default=None,
                        help="Path to claw-eval config YAML (provides judge model settings)")
    parser.add_argument("--trace-dir", "-t", default=None,
                        help="Directory containing .jsonl trace files and batch_results.json")
    parser.add_argument("--tasks-dir", default=None,
                        help="Directory containing task YAML definitions")
    parser.add_argument("--output-dir", "-o", default=None,
                        help="Output base directory (results saved under <output-dir>/<trace-name>/)")
    parser.add_argument("--judge-model", default=None,
                        help="Override judge model ID")
    parser.add_argument("--judge-base-url", default=None,
                        help="Override judge API base URL")
    parser.add_argument("--judge-api-key", default=None,
                        help="Override judge API key")
    args = parser.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    try:
        if args.config is not None:
            config_path = expand_report_path(args.config, flag="--config")
            validate_file_target(config_path, flag="--config", raw=args.config)
            args.config = str(config_path)
        for attr, flag in (("trace_dir", "--trace-dir"), ("tasks_dir", "--tasks-dir")):
            raw_dir = getattr(args, attr)
            if raw_dir is not None and (
                raw_dir == "" or has_control_chars(raw_dir) or raw_dir.strip(" ")
            ):
                resolved_dir = expand_report_path(raw_dir, flag=flag)
                validate_dir_target(resolved_dir, flag=flag)
                setattr(args, attr, str(resolved_dir))
        if args.output_dir is not None:
            output_base_path = expand_report_path(args.output_dir, flag="--output-dir")
            validate_dir_target(output_base_path, flag="--output-dir")
            output_base = str(output_base_path)
        else:
            output_base = "results"
    except (ValueError, IsADirectoryError, NotADirectoryError) as error:
        parser.error(str(error))

    try:
        settings = load_config(args.config, args)
        trace_dir = report_fs_path(settings["trace_dir"])
    except (OSError, ValueError, TypeError, yaml.YAMLError) as error:
        sys.exit(f"Error: {error}")

    # Resolve trace dir
    explicit_trace_dir = bool(args.trace_dir and args.trace_dir.strip())
    if not explicit_trace_dir and os.path.isdir(trace_dir):
        # If trace_dir points to the parent "traces" dir, find latest
        latest = find_latest_batch_dir(Path(trace_dir))
        if latest:
            trace_dir = str(latest)
            print(f"Using latest trace dir: {trace_dir}", file=sys.stderr)
        else:
            print(f"Error: no batch results found in: {trace_dir}", file=sys.stderr)
            sys.exit(1)

    if not os.path.isdir(trace_dir):
        print(f"Error: trace directory not found: {trace_dir}", file=sys.stderr)
        sys.exit(1)

    # Keep a named directory's alias. Resolve dot paths so "." and ".."
    # cannot send reports to the output base or its parent.
    trace_path = Path(trace_dir)
    trace_name = trace_path.name
    if trace_name in ("", ".."):
        trace_name = trace_path.resolve().name
    if not trace_name:
        parser.error("a filesystem root cannot supply a trace directory name")

    # Generate exactly the reports whose destinations passed preflight.
    trace_files = sorted(_trial_files(trace_path))
    if trace_files:
        if not settings["judge_api_key"]:
            print(
                "Error: judge api_key not configured. Use --config or --judge-api-key.",
                file=sys.stderr,
            )
            sys.exit(1)
        if not settings["judge_model_id"]:
            print(
                "Error: judge model_id not configured. Use --config or --judge-model.",
                file=sys.stderr,
            )
            sys.exit(1)

        try:
            tasks_dir = report_fs_path(settings["tasks_dir"])
        except UnicodeEncodeError as error:
            sys.exit(f"Error: invalid tasks directory: {error}")

    batch_results_path = os.path.join(trace_dir, "batch_results.json")
    if not os.path.exists(batch_results_path):
        print(f"Error: batch_results.json not found in: {trace_dir}", file=sys.stderr)
        sys.exit(1)

    print(f"Step 2: Reading {batch_results_path}", file=sys.stderr)
    try:
        with open(batch_results_path, encoding="utf-8-sig") as f:
            data = json.load(f, object_pairs_hook=unique_batch_fields)
        validate_pass_flags(data)
        totals = _trial_totals(data)
    except ValueError as error:
        sys.exit(f"Error: batch_results.json: {error}")

    batch_summary_src = Path(trace_dir) / "batch_summary.json"
    try:
        summary_bytes, verified_time = checked_batch_summary(batch_summary_src, data)
    except (OSError, ValueError) as error:
        sys.exit(f"Error: batch_summary.json: {error}. Check the batch before exporting.")

    # Setup output directory: use trace directory name under output_base
    output_dir = os.path.join(output_base, trace_name)

    try:
        with reserve_export_directory(Path(output_dir)):
            # Different archives can share a trace name. Without a source summary
            # we can neither replace an existing one nor assume it belongs to us.
            batch_summary_dst = Path(output_dir) / "batch_summary.json"
            if summary_bytes is None:
                try:
                    batch_summary_dst.lstat()
                except FileNotFoundError:
                    pass
                except OSError as error:
                    sys.exit(f"Error: cannot check {batch_summary_dst}: {error}")
                else:
                    sys.exit(
                        f"Error: no input batch_summary.json to replace {batch_summary_dst}. "
                        "Choose a fresh --output-dir."
                    )

            # Check all destinations before generating any trial reports.
            txt_path = Path(output_dir) / "summary.txt"
            csv_path = Path(output_dir) / "summary.csv"
            json_path = Path(output_dir) / "report.json"
            targets = [txt_path, csv_path, json_path]
            modes = {}
            for target in targets:
                try:
                    info = target.lstat()
                except FileNotFoundError:
                    continue
                except OSError as error:
                    sys.exit(f"Error: cannot check {target}: {error}")
                if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
                    sys.exit(
                        f"Error: expected a regular file without links at {target}. "
                        "Choose a fresh --output-dir."
                    )

                if not os.access(target, os.W_OK):
                    sys.exit(f"Error: cannot write {target}. Choose a fresh --output-dir.")
                modes[target] = info.st_mode & 0o777

            if summary_bytes is not None and batch_summary_dst.is_dir():
                sys.exit(
                    f"Error: expected a file at {batch_summary_dst}. Choose a fresh --output-dir."
                )

            report_dir = Path(output_dir) / "reports"
            sources = [Path(batch_results_path), *trace_files]
            if args.config is not None:
                sources.append(Path(args.config))
            planned = targets + [trial_report_path(report_dir, trace) for trace in trace_files]
            try:
                copy_summary = summary_bytes is not None and (
                    not batch_summary_dst.exists() or not batch_summary_src.samefile(batch_summary_dst)
                )
                if summary_bytes is not None:
                    sources.append(batch_summary_src)
                if copy_summary:
                    planned.append(batch_summary_dst)
                check_report_inputs(sources, planned)
            except (OSError, ValueError) as error:
                sys.exit(f"Error: cannot export reports: {error}. Choose a fresh --output-dir.")

            report_dir.mkdir(parents=True, exist_ok=True)
            if trace_files:
                generate_reports(
                    trace_dir,
                    tasks_dir,
                    str(report_dir),
                    settings["judge_api_key"],
                    settings["judge_base_url"],
                    settings["judge_model_id"],
                    trace_files=trace_files,
                )
            elif any(report_dir.glob("*.json")):
                # Archived batches can retain their own reports after removing raw traces.
                print("Found existing reports, skipping generation.", file=sys.stderr)

            # Step 3: Load reports and build summary
            print(f"Step 3: Building summary table...", file=sys.stderr)
            reports = load_reports(report_dir)
            rows = build_summary_table(data, reports)

            structured = build_structured_data(
                data,
                reports,
                report_path_text(trace_name),
                verified_time=verified_time,
                totals=totals,
                summary_bytes=summary_bytes,
            )
            summary = structured["summary"]
            summary_text = (
                render_table(rows)
                + f"\n\nSummary: {summary['total_tasks']} tasks, "
                + f"{summary['passed_tasks']} passed ({summary['pass_rate']}%)\n"
                + f"Trials: {summary['total_trials']} total, "
                + f"{summary['passed_trials']} passed ({summary['trial_pass_rate']}%)\n"
            )
            summary_csv = render_csv(rows)

            # Finish every write (including buffered close) before replacing any
            # aggregate. Each rename publishes one complete file on the same filesystem.
            try:
                stage = Path(tempfile.mkdtemp(dir=output_dir))
                try:
                    (stage / txt_path.name).write_text(summary_text, encoding="utf-8")
                    (stage / csv_path.name).write_text(
                        summary_csv, encoding="utf-8", newline=""
                    )
                    with (stage / json_path.name).open("w", encoding="utf-8") as stream:
                        json.dump(structured, stream, indent=2, ensure_ascii=False)

                    # Keep in-place inputs untouched. Copy the verified bytes even
                    # when a resume has changed the source since we read it.
                    if copy_summary:
                        (stage / batch_summary_dst.name).write_bytes(summary_bytes)
                        targets.append(batch_summary_dst)
                        modes[batch_summary_dst] = 0o600

                    for target, mode in modes.items():
                        (stage / target.name).chmod(mode)
                    _publish_aggregates(stage, targets)
                finally:
                    _cleanup_export_dir(stage)
            except (OSError, ValueError) as error:
                sys.exit(f"Error: cannot export batch reports to {output_dir}: {error}")

    except ExportBusyError as error:
        sys.exit(f"Error: cannot export batch reports to {output_dir}: {error}")

    print(f"\nResults saved to: {report_path_text(output_dir)}/")
    print(f"  Summary:  {report_path_text(txt_path)}")
    print(f"            {report_path_text(csv_path)}")
    print(f"  Report:   {report_path_text(json_path)}")
    print(f"  Reports:  {report_path_text(report_dir)}/ ({len(reports)} files)")
    print()
    print(summary_text)


if __name__ == "__main__":
    main()
