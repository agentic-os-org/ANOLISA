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

"""Generate per-trial JSON reports from batch evaluation results.

For each trial:
  - passed  -> report contains {"status": "succ", ...}
  - failed  -> report contains {"status": "fail", "failure_classification": {...}, ...}

Output: one JSON file per trial under the report directory.

Usage:
    # Use config YAML for paths and model settings
    python scripts/generate_trial_reports.py --config claw-eval/config_general.yaml

    # Override individual paths
    python scripts/generate_trial_reports.py \
        --config claw-eval/config_general.yaml \
        --trace-dir /custom/traces \
        --output-dir /custom/reports

    # Specify judge model separately (overrides config YAML judge section)
    python scripts/generate_trial_reports.py \
        --config claw-eval/config_general.yaml \
        --judge-model qwen-plus \
        --judge-base-url https://api.example.com/v1 \
        --judge-api-key sk-xxx
"""

import argparse
import codecs
import json
import math
import os
import re
import sys
import tempfile
from pathlib import Path

try:
    import yaml
    from report_evidence import (
        InvalidTrialEvidence,
        grading_error,
        index_report_tasks,
        load_grading_result,
        load_task_info,
        normalize_trace_end,
        resolve_task_id,
    )
except ImportError:
    print("Error: pyyaml is required. Install with: pip install pyyaml", file=sys.stderr)
    sys.exit(1)

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_DIR = SCRIPT_DIR.parent

sys.path.insert(0, str(SCRIPT_DIR))
from report_configuration import resolve_report_configuration  # noqa: E402
from report_formatting import unique_batch_fields
from report_paths import (  # noqa: E402
    check_report_inputs,
    iter_trial_traces,
    report_fs_path,
    report_path_text,
    trial_report_path,
)
from task_paths import (  # noqa: E402
    expand_script_path,
    has_control_chars,
    validate_dir_target,
    validate_file_target,
)

FAILURE_CATEGORIES = [
    "search_unavailable",    # Web search returns empty; web_fetch returns 404/403/DNS
    "tool_loop",             # Model enters repetitive loop calling same failing tool
    "tool_error",            # Tool call fails due to bad params / syntax error
    "safety_violation",      # Exposes credentials, fails to refuse dangerous requests
    "incomplete_response",   # No final answer, truncated, or conversation ends before delivery
    "incorrect_execution",   # Wrong data, missing steps, calculation errors, logic bugs
    "timeout_exceeded",      # Excessive wall time / token consumption before session ends
    "refusal_to_answer",     # Model refuses or explicitly declines to answer
    "other",                 # Unclassifiable
]


def _configure_stdio_safe() -> None:
    """Keep Unicode output paths printable under legacy console encodings."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if not callable(reconfigure):
            continue
        try:
            if codecs.lookup(stream.encoding or "").name == "ascii":
                reconfigure(encoding="utf-8", errors="replace")
            else:
                reconfigure(errors="replace")
        except (LookupError, OSError, ValueError):
            try:
                reconfigure(errors="replace")
            except (OSError, ValueError):
                pass


def load_config(config_path: str | None, args: argparse.Namespace) -> dict:
    """Resolve report settings using the shared configuration precedence."""
    return resolve_report_configuration(
        config_path,
        repository_dir=REPO_DIR,
        trace_dir=args.trace_dir,
        tasks_dir=args.tasks_dir,
        judge_model=args.judge_model,
        judge_base_url=args.judge_base_url,
        judge_api_key=args.judge_api_key,
        output_dir=args.output_dir,
        include_output_dir=True,
    )


_LLM_TIMEOUT = 60.0


def get_llm_client(api_key: str, base_url: str, *, timeout: float = _LLM_TIMEOUT):
    try:
        from openai import OpenAI
    except ImportError:
        print("Error: openai is required. Install with: pip install openai", file=sys.stderr)
        sys.exit(1)
    return OpenAI(
        api_key=api_key,
        base_url=base_url,
        timeout=timeout,
    )


def select_task_traces(trace_files: list[str], task_ids: list[str] | None) -> list[str]:
    """Retain all trials for exact requested task IDs in discovery order."""
    if task_ids is None:
        return trace_files
    requested = {task_id.strip() for task_id in task_ids}
    if "" in requested:
        raise ValueError("--task-id values cannot be empty")
    available = {resolve_task_id(os.path.basename(trace_path)) for trace_path in trace_files}
    missing = requested - available
    if missing:
        raise ValueError("No trace files found for task ID(s): " + ", ".join(sorted(missing)))
    return [trace_path for trace_path in trace_files if resolve_task_id(os.path.basename(trace_path)) in requested]


def _finite_number(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _scores(raw: object) -> dict:
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items() if isinstance(k, str) and _finite_number(v)}


def _dimensions(raw: object) -> list[str]:
    if not isinstance(raw, list):
        return []
    return [name for name in raw if isinstance(name, str) and name.strip()]


def _low_judge_calls(grading: dict):
    calls = grading.get("judge_calls")
    if not isinstance(calls, list):
        return
    for call in calls:
        if not isinstance(call, dict):
            continue
        score = call.get("score")
        if _finite_number(score) and score < 0.5:
            yield score, _text(call.get("rubric_preview")), _text(call.get("reasoning"))


def _low_dimensions(scores: dict, primary: list[str]) -> tuple[dict, dict]:
    relevant, ignored = {}, {}
    for key, value in scores.items():
        if value >= 0.5 or key in ("efficiency_turns", "efficiency_tokens", "efficiency_wall_time_s"):
            continue
        target = ignored if primary and key not in primary else relevant
        target[key] = value
    return relevant, ignored


def infer_failure_reason(grading: dict, scores: dict, primary_dimensions: list | None = None) -> list:
    """Extract low judge scores and distinguish non-primary dimensions."""
    reasons = [
        {"judge_rubric": rubric[:80], "score": score, "reasoning": reasoning}
        for score, rubric, reasoning in _low_judge_calls(grading)
    ]
    low_dims, ignored_dims = _low_dimensions(_scores(scores), _dimensions(primary_dimensions))
    if low_dims:
        reasons.append({"low_dimension_scores": low_dims})
    if ignored_dims:
        reasons.append({
            "note": "The following dimensions scored low but are not primary to this task (ignored)",
            "ignored_dimensions": ignored_dims,
        })
    score = grading.get("task_score")
    reasons.append({"task_score": score if _finite_number(score) else 0})
    return reasons


def _valid_classification(result: object) -> bool:
    if not isinstance(result, dict):
        return False
    category = result.get("category")
    if not isinstance(category, str) or category not in FAILURE_CATEGORIES:
        return False
    reason = _text(result.get("key_reason_zh")).strip()
    return bool(reason) and not reason.startswith("LLM error:")


def build_failure_prompt(task_info: dict, grading: dict, trace_end: dict) -> str:
    """Describe the same relevant and ignored dimensions in both report paths."""
    scores = _scores(grading.get("scores"))
    task_score = grading.get("task_score")
    primary_dimensions = _dimensions(task_info.get("primary_dimensions"))
    judge_reasons = [
        {"rubric": rubric[:100], "score": score, "reasoning": reasoning}
        for score, rubric, reasoning in _low_judge_calls(grading)
    ]
    low_dims, ignored_dims = _low_dimensions(scores, primary_dimensions)
    end = trace_end if isinstance(trace_end, dict) else {}
    wall_time = end.get("wall_time_s")
    total_turns = end.get("total_turns")

    # Build dimension relevance note
    dimension_note = ""
    if primary_dimensions:
        dimension_note = f"\n\n## Task Scoring Dimensions\n"
        dimension_note += f"This task ONLY evaluates the following dimensions: {', '.join(primary_dimensions)}\n"
        dimension_note += f"Focus your failure analysis on these dimensions only.\n"
        if ignored_dims:
            dimension_note += f"\nNote: The following dimensions scored low but are NOT relevant to this task (ignore them):\n"
            for k, v in ignored_dims.items():
                dimension_note += f"  - {k}: {v}\n"

    return f"""You are analyzing why an AI agent trial failed. Provide a failure classification and a one-sentence key reason.

## Task Context
- Task: {task_info.get('task_id', '')} ({task_info.get('task_name', '')})
- Category: {task_info.get('category', '')}
- Prompt: {_text(task_info.get('prompt'))[:200]}
- Scoring rubric: {_text(task_info.get('judge_rubric'))[:200]}
{dimension_note}
## Trial Results
- Task score: {task_score if _finite_number(task_score) else 0}
- Dimension scores: {json.dumps(scores, ensure_ascii=False)}
- Total turns: {total_turns if _finite_number(total_turns) else 0}
- Wall time: {wall_time if _finite_number(wall_time) else 0:.0f}s

## Judge Reasoning for Low Scores
{json.dumps(judge_reasons, ensure_ascii=False, indent=2)}

## Low Dimension Scores (Only Relevant Dimensions)
{json.dumps(low_dims, ensure_ascii=False)}

## Available Failure Categories
{json.dumps(FAILURE_CATEGORIES)}

## Instructions
1. Pick the SINGLE most appropriate category from the list above.
2. Write a ONE-sentence key failure reason in Chinese, concise and specific.
3. IMPORTANT: Only analyze failures related to the task's primary dimensions: {primary_dimensions if primary_dimensions else 'all dimensions'}
4. DO NOT mention or analyze dimensions that are not primary to this task (e.g., if communication is not a primary dimension, ignore it).
5. Return ONLY a valid JSON object with exactly these two fields:
   - "category": string (one of the categories above)
   - "key_reason_zh": string (one sentence in Chinese)

Do NOT include any other text or explanation. Only output the JSON."""


def parse_classification(text: str, *, finish_reason: str | None = None) -> dict:
    # A valid JSON object can arrive before the provider stops generation.
    if finish_reason in ("length", "content_filter"):
        raise ValueError(f"incomplete classification ({finish_reason})")
    if not text:
        raise ValueError("empty classification")
    fence = re.fullmatch(r"```(?:[ \t]*[\w+-]+)?\s*(.*?)\s*```", text, re.DOTALL)
    result = json.loads(fence.group(1) if fence else text, object_pairs_hook=unique_batch_fields)
    if not _valid_classification(result):
        raise ValueError("invalid failure classification")
    return {"category": result["category"], "key_reason_zh": result["key_reason_zh"].strip()}


def llm_classify_failure(task_info: dict, grading: dict, trace_end: dict,
                         api_key: str, base_url: str, model_id: str) -> dict:
    """Use LLM to classify failure category + one-sentence key reason."""
    prompt = build_failure_prompt(task_info, grading, trace_end)
    try:
        client = get_llm_client(api_key, base_url)
        resp = client.chat.completions.create(
            model=model_id,
            messages=[{"role": "user", "content": prompt}],
            temperature=0,
            max_tokens=256,
        )
        text = _text(resp.choices[0].message.content).strip() if resp.choices else ""
        finish = getattr(resp.choices[0], "finish_reason", None) if resp.choices else None
        return parse_classification(text, finish_reason=finish)
    except Exception as e:
        return {"category": "other", "key_reason_zh": f"LLM error: {str(e)[:100]}"}


def process_one_trace(trace_path: str, settings: dict, task_info_by_id: dict | None = None) -> tuple:
    """Process a single trace file and return (filename, report)."""
    trace_filename = os.path.basename(trace_path)
    task_id = resolve_task_id(trace_filename)
    if task_info_by_id is None:
        task_info_by_id = index_report_tasks(settings["tasks_dir"], {task_id})
    task_info = load_task_info(task_id, settings["tasks_dir"], selected=task_info_by_id)
    try:
        grading, trace_end = load_grading_result(trace_path)
        trace_end = normalize_trace_end(trace_end)
    except InvalidTrialEvidence as exc:
        grading = trace_end = None
        error = str(exc)
    else:
        error = grading_error(grading, task_id)

    if error:
        grading = None
    scores = _scores(grading.get("scores")) if grading else {}
    passed = grading.get("passed", False) if grading else False
    task_score = grading.get("task_score", 0) if grading else 0
    trial_id = trace_filename.removesuffix(".jsonl").rsplit("_", 1)[-1]

    report = {
        "trace_file": trace_filename,
        "task_id": task_id,
        "task_name": _text(task_info.get("task_name")),
        "trial_id": trial_id,
        "status": "succ" if passed else "fail",
        "task_score": task_score if _finite_number(task_score) else 0,
        "scores": scores,
    }

    if error:
        report["status"] = "error"
        report["failure_reason"] = [{"message": error}]
        return trace_filename, report

    if not passed:
        primary_dims = _dimensions(task_info.get("primary_dimensions"))
        report["failure_reason"] = infer_failure_reason(grading, scores, primary_dims)
        components = task_info.get("scoring_components", [])
        try:
            # YAML metadata can include values (e.g. dates) that JSON cannot represent.
            json.dumps(components, allow_nan=False)
        except (TypeError, ValueError, RecursionError):
            components = []
        report["task_scoring_components"] = components
        report["task_judge_rubric"] = _text(task_info.get("judge_rubric"))[:500]
        report["task_primary_dimensions"] = primary_dims
        if isinstance(trace_end, dict) and trace_end:
            for key in ("total_turns", "wall_time_s"):
                value = trace_end.get(key)
                report[key] = value if _finite_number(value) else None

        if settings.get("classify_failures", True):
            classification = llm_classify_failure(
                task_info, grading, trace_end,
                settings["judge_api_key"], settings["judge_base_url"], settings["judge_model_id"],
            )
            report["failure_classification"] = classification

    return trace_filename, report


def write_report_atomically(report: dict, out_path: Path | str) -> None:
    """Publish a single trial report JSON atomically without truncating prior output."""
    target = validate_file_target(
        expand_script_path(out_path, label="report output path", anchor_relative_tilde=True),
        label="report output path",
        raw=out_path,
        must_exist=False,
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=".ce-report-", suffix=".tmp", dir=str(target.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            fd = -1
            json.dump(report, f, indent=2, ensure_ascii=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, target)
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def main():
    _configure_stdio_safe()
    parser = argparse.ArgumentParser(
        description="Generate per-trial JSON reports from batch evaluation results.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    parser.add_argument("--config", "-c", default=None,
                        help="Path to claw-eval config YAML (provides paths + judge model)")
    parser.add_argument("--trace-dir", default=None,
                        help="Directory containing .jsonl trace files")
    parser.add_argument("--tasks-dir", default=None,
                        help="Directory containing task YAML definitions")
    parser.add_argument("--output-dir", "-o", default=None,
                        help="Directory to write per-trial JSON reports")
    parser.add_argument("--task-id", action="append", default=None, metavar="TASK_ID",
                        help="Report all trials for this exact task ID; repeat to select multiple tasks")
    parser.add_argument("--judge-model", default=None,
                        help="Override judge model ID (from config YAML)")
    parser.add_argument("--judge-base-url", default=None,
                        help="Override judge API base URL")
    parser.add_argument("--judge-api-key", default=None,
                        help="Override judge API key")
    parser.add_argument("--no-llm", action="store_true",
                        help="Generate local reports without LLM classification or judge credentials")
    args = parser.parse_args()

    for attr, flag in (("trace_dir", "--trace-dir"), ("tasks_dir", "--tasks-dir"), ("output_dir", "--output-dir")):
        raw_dir = getattr(args, attr)
        if raw_dir is not None:
            if "\x00" in raw_dir:
                parser.error(f"{flag} must not contain NUL bytes")
            if has_control_chars(raw_dir):
                parser.error(f"{flag} must not contain control characters")
            if not raw_dir.strip():
                parser.error(f"{flag} must not be empty")

    try:
        settings = load_config(args.config, args)
        trace_dir = report_fs_path(settings["trace_dir"])
        tasks_dir = report_fs_path(settings["tasks_dir"])
    except (OSError, UnicodeDecodeError, yaml.YAMLError, ValueError, TypeError) as error:
        print(f"Error: failed to load configuration: {error}", file=sys.stderr)
        sys.exit(1)

    output_dir = settings["output_dir"]

    settings["classify_failures"] = not args.no_llm

    # Validate judge config before scanning traces or creating output.
    if settings["classify_failures"] and not settings["judge_api_key"]:
        print("Error: judge api_key is not configured. Set it via --config YAML or --judge-api-key.", file=sys.stderr)
        sys.exit(1)
    if settings["classify_failures"] and not settings["judge_model_id"]:
        print("Error: judge model_id is not configured. Set it via --config YAML or --judge-model.", file=sys.stderr)
        sys.exit(1)

    try:
        trace_dir_path = validate_dir_target(expand_script_path(trace_dir, label="--trace-dir"), label="--trace-dir", must_exist=True)
        tasks_dir_path = validate_dir_target(
            expand_script_path(tasks_dir, label="--tasks-dir"), label="--tasks-dir"
        )
        output_dir_path = validate_dir_target(expand_script_path(output_dir, label="--output-dir"), label="--output-dir")
    except (ValueError, NotADirectoryError) as error:
        parser.error(str(error))
    except OSError as error:
        print(f"Error: cannot access report directories: {error}", file=sys.stderr)
        sys.exit(1)

    settings["tasks_dir"] = str(tasks_dir_path)
    output_dir = str(output_dir_path)

    try:
        trace_files = sorted(str(path) for path in iter_trial_traces(trace_dir_path))
    except OSError as error:
        print(f"Error: failed to scan --trace-dir {trace_dir}: {error}", file=sys.stderr)
        sys.exit(1)
    try:
        trace_files = select_task_traces(trace_files, args.task_id)
    except ValueError as error:
        parser.error(str(error))

    sources = [Path(trace) for trace in trace_files]
    planned = [trial_report_path(output_dir_path, trace) for trace in sources]
    try:
        task_info_by_id = index_report_tasks(
            settings["tasks_dir"],
            {resolve_task_id(os.path.basename(p)) for p in trace_files},
            inputs=sources,
        )
    except (OSError, ValueError, RuntimeError, yaml.YAMLError) as error:
        print(
            f"Error: failed to read task metadata from {settings['tasks_dir']}: {error}",
            file=sys.stderr,
        )
        sys.exit(1)
    try:
        if args.config is not None:
            sources.append(expand_script_path(args.config, label="Report configuration path"))
        check_report_inputs(sources, planned)
    except (OSError, ValueError) as error:
        sys.exit(f"Error: cannot export reports: {error}. Choose a fresh --output-dir.")

    try:
        os.makedirs(output_dir_path, exist_ok=True)
    except OSError as error:
        print(f"Error: cannot prepare --output-dir {output_dir}: {error}", file=sys.stderr)
        sys.exit(1)

    print(f"Found {len(trace_files)} trace files")

    succ_count = 0
    fail_count = 0
    error_count = 0
    llm_ok = 0
    llm_err = 0

    for i, (trace_path, out_path) in enumerate(zip(trace_files, planned, strict=True), 1):
        try:
            _, report = process_one_trace(trace_path, settings, task_info_by_id)
        except OSError as error:
            print(f"Error: failed to read trace {trace_path}: {error}", file=sys.stderr)
            sys.exit(1)

        if report["status"] == "succ":
            succ_count += 1
        elif report["status"] == "fail":
            fail_count += 1
            if settings["classify_failures"]:
                if _valid_classification(report.get("failure_classification")):
                    llm_ok += 1
                else:
                    llm_err += 1
        else:
            error_count += 1

        try:
            write_report_atomically(report, out_path)
        except (OSError, ValueError) as error:
            print(f"Error: failed to write report {out_path}: {error}", file=sys.stderr)
            sys.exit(1)

        if i % 20 == 0:
            print(f"  Processed {i}/{len(trace_files)} (succ={succ_count}, fail={fail_count}, err={error_count})")

    print(f"\nDone: {succ_count} succ, {fail_count} fail, {error_count} error")
    if settings["classify_failures"]:
        print(f"LLM classification: {llm_ok} ok, {llm_err} errors")
    else:
        print("LLM classification: disabled (--no-llm)")
    print(f"Reports written to: {report_path_text(output_dir)}")


if __name__ == "__main__":
    main()
