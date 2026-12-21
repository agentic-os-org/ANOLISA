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
        grading_error,
        index_report_tasks,
        load_grading_result,
        load_task_info,
    )
except ImportError:
    print("Error: pyyaml is required. Install with: pip install pyyaml", file=sys.stderr)
    sys.exit(1)

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_DIR = SCRIPT_DIR.parent

sys.path.insert(0, str(SCRIPT_DIR))
from report_configuration import resolve_report_configuration  # noqa: E402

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

_FAILURE_CATEGORY_SET = frozenset(FAILURE_CATEGORIES)
_EFFICIENCY_KEYS = frozenset({"efficiency_turns", "efficiency_tokens", "efficiency_wall_time_s"})


def _finite_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _text_preview(value: object, limit: int) -> str:
    return value[:limit] if isinstance(value, str) else ""


def _normalize_primary_dimensions(raw: object) -> list[str]:
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, str) and item]


def _collect_low_judge_calls(grading: object, *, rubric_limit: int, rubric_key: str) -> list[dict]:
    if not isinstance(grading, dict):
        return []
    raw_calls = grading.get("judge_calls")
    if not isinstance(raw_calls, list):
        return []
    low_calls: list[dict] = []
    for jc in raw_calls:
        if not isinstance(jc, dict):
            continue
        score = _finite_number(jc.get("score", 1.0))
        if score is None or score >= 0.5:
            continue
        reasoning = jc.get("reasoning")
        low_calls.append(
            {
                rubric_key: _text_preview(jc.get("rubric_preview"), rubric_limit),
                "score": jc.get("score"),
                "reasoning": reasoning if isinstance(reasoning, str) else "",
            }
        )
    return low_calls


def _collect_low_dimensions(scores: object) -> dict[str, int | float]:
    if not isinstance(scores, dict):
        return {}
    low_dims: dict[str, int | float] = {}
    for key, val in scores.items():
        if not isinstance(key, str) or key in _EFFICIENCY_KEYS:
            continue
        numeric = _finite_number(val)
        if numeric is not None and numeric < 0.5:
            low_dims[key] = val
    return low_dims


def _strip_markdown_fence(text: str) -> str:
    cleaned = text.strip()
    if not cleaned.startswith("```"):
        return cleaned
    if "\n" in cleaned:
        cleaned = cleaned.split("\n", 1)[1]
    else:
        cleaned = re.sub(r"^```(?:[A-Za-z][A-Za-z0-9_-]*[ \t]*)?", "", cleaned)
    cleaned = cleaned.strip().removesuffix("```")
    return cleaned.strip()


def _is_valid_classification(fc: object) -> bool:
    if not isinstance(fc, dict):
        return False
    category = fc.get("category")
    if not isinstance(category, str) or category not in _FAILURE_CATEGORY_SET:
        return False
    reason = fc.get("key_reason_zh")
    return (
        isinstance(reason, str)
        and bool(reason.strip())
        and not reason.startswith("LLM error:")
    )


def _parse_classification_response(raw_text: object) -> dict:
    if not isinstance(raw_text, str) or not raw_text.strip():
        raise ValueError("empty LLM classification response")
    parsed = json.loads(_strip_markdown_fence(raw_text))
    if not isinstance(parsed, dict):
        raise TypeError(f"expected JSON object, got {type(parsed).__name__}")
    category = parsed.get("category")
    if not isinstance(category, str) or category not in _FAILURE_CATEGORY_SET:
        raise ValueError(f"invalid failure category: {category!r}")
    reason = parsed.get("key_reason_zh")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("missing or empty key_reason_zh")
    return {"category": category, "key_reason_zh": reason.strip()}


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


def get_llm_client(api_key: str, base_url: str):
    try:
        from openai import OpenAI
    except ImportError:
        print("Error: openai is required. Install with: pip install openai", file=sys.stderr)
        sys.exit(1)
    return OpenAI(
        api_key=api_key,
        base_url=base_url,
    )


def resolve_task_id(trace_filename: str) -> str:
    """Extract task_id from trace filename.

    E.g. 'C01zh_mortgage_prepay_49bda690.jsonl' -> 'C01zh_mortgage_prepay'
    """
    base = trace_filename.removesuffix(".jsonl")
    parts = base.rsplit("_", 1)
    return parts[0] if len(parts) == 2 else base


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


def infer_failure_reason(grading: dict, scores: dict, primary_dimensions: list | None = None) -> list:
    """Extract structured failure info from judge scores and reasoning.
    
    Args:
        grading: The grading result dict
        scores: The dimension scores dict
        primary_dimensions: List of primary dimensions for this task. If provided,
                           only include failures related to these dimensions.
    """
    reasons = _collect_low_judge_calls(grading, rubric_limit=80, rubric_key="judge_rubric")

    # Get all low dimensions
    all_low_dims = _collect_low_dimensions(scores)
    primary_list = _normalize_primary_dimensions(primary_dimensions)

    # Filter to only primary dimensions if specified
    if primary_list:
        low_dims = {k: v for k, v in all_low_dims.items() if k in primary_list}
        ignored_dims = {k: v for k, v in all_low_dims.items() if k not in primary_list}

        if low_dims:
            reasons.append({"low_dimension_scores": low_dims})
        if ignored_dims:
            reasons.append({
                "note": "The following dimensions scored low but are not primary to this task (ignored)",
                "ignored_dimensions": ignored_dims
            })
    else:
        if all_low_dims:
            reasons.append({"low_dimension_scores": all_low_dims})

    task_score = grading.get("task_score", 0) if isinstance(grading, dict) else 0
    reasons.append({"task_score": task_score})
    return reasons


def llm_classify_failure(task_info: dict, grading: dict, trace_end: dict,
                         api_key: str, base_url: str, model_id: str) -> dict:
    """Use LLM to classify failure category + one-sentence key reason."""
    safe_task_info = task_info if isinstance(task_info, dict) else {}
    safe_grading = grading if isinstance(grading, dict) else {}
    safe_trace_end = trace_end if isinstance(trace_end, dict) else {}
    raw_scores = safe_grading.get("scores")
    scores = raw_scores if isinstance(raw_scores, dict) else {}
    task_score = safe_grading.get("task_score", 0)
    primary_dimensions = _normalize_primary_dimensions(safe_task_info.get("primary_dimensions"))

    judge_reasons = _collect_low_judge_calls(safe_grading, rubric_limit=100, rubric_key="rubric")

    # Only include low dimensions that are relevant to this task
    all_low_dims = _collect_low_dimensions(scores)

    # Filter to only include dimensions that are primary for this task
    # If task has no primary_dimensions defined, include all low dimensions
    if primary_dimensions:
        low_dims = {k: v for k, v in all_low_dims.items() if k in primary_dimensions}
        ignored_dims = {k: v for k, v in all_low_dims.items() if k not in primary_dimensions}
    else:
        low_dims = all_low_dims
        ignored_dims = {}

    wall_time = _finite_number(safe_trace_end.get("wall_time_s")) or 0.0
    total_turns = safe_trace_end.get("total_turns", 0)

    # Build dimension relevance note
    dimension_note = ""
    if primary_dimensions:
        dimension_note = "\n\n## Task Scoring Dimensions\n"
        dimension_note += f"This task ONLY evaluates the following dimensions: {', '.join(primary_dimensions)}\n"
        dimension_note += "Focus your failure analysis on these dimensions only.\n"
        if ignored_dims:
            dimension_note += "\nNote: The following dimensions scored low but are NOT relevant to this task (ignore them):\n"
            for k, v in ignored_dims.items():
                dimension_note += f"  - {k}: {v}\n"

    prompt = f"""You are analyzing why an AI agent trial failed. Provide a failure classification and a one-sentence key reason.

## Task Context
- Task: {safe_task_info.get('task_id', '')} ({safe_task_info.get('task_name', '')})
- Category: {safe_task_info.get('category', '')}
- Prompt: {_text_preview(safe_task_info.get('prompt'), 200)}
- Scoring rubric: {_text_preview(safe_task_info.get('judge_rubric'), 200)}
{dimension_note}
## Trial Results
- Task score: {task_score}
- Dimension scores: {json.dumps(scores, ensure_ascii=False, default=str)}
- Total turns: {total_turns}
- Wall time: {wall_time:.0f}s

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

    try:
        client = get_llm_client(api_key, base_url)
        resp = client.chat.completions.create(
            model=model_id,
            messages=[{"role": "user", "content": prompt}],
            temperature=0,
            max_tokens=256,
        )
        choices = getattr(resp, "choices", None)
        if not isinstance(choices, (list, tuple)) or not choices:
            raise ValueError("LLM response contained no choices")
        message = getattr(choices[0], "message", None)
        content = getattr(message, "content", None)
        return _parse_classification_response(content)
    except Exception as e:
        return {"category": "other", "key_reason_zh": f"LLM error: {str(e)[:100]}"}


def process_one_trace(trace_path: str, settings: dict, task_info_by_id: dict | None = None) -> tuple:
    """Process a single trace file and return (filename, report)."""
    trace_filename = os.path.basename(trace_path)
    task_id = resolve_task_id(trace_filename)
    if task_info_by_id is None:
        task_info_by_id = index_report_tasks(settings["tasks_dir"], {task_id})
    task_info = load_task_info(task_id, settings["tasks_dir"], selected=task_info_by_id)
    grading, trace_end = load_grading_result(trace_path)
    error = grading_error(grading, task_id)

    if error:
        grading = None
    raw_scores = grading.get("scores") if isinstance(grading, dict) else None
    scores = raw_scores if isinstance(raw_scores, dict) else {}
    passed = isinstance(grading, dict) and grading.get("passed") is True
    task_score = grading.get("task_score", 0) if isinstance(grading, dict) else 0
    trial_id = trace_filename.removesuffix(".jsonl").rsplit("_", 1)[-1]

    report = {
        "trace_file": trace_filename,
        "task_id": task_id,
        "task_name": task_info.get("task_name", ""),
        "trial_id": trial_id,
        "status": "succ" if passed else "fail",
        "task_score": task_score,
        "scores": scores,
    }

    if error:
        report["status"] = "error"
        report["failure_reason"] = [{"message": error}]
        return trace_filename, report

    if not passed:
        primary_dims = _normalize_primary_dimensions(task_info.get("primary_dimensions"))
        report["failure_reason"] = infer_failure_reason(grading, scores, primary_dims)
        report["task_scoring_components"] = task_info.get("scoring_components", [])
        report["task_judge_rubric"] = _text_preview(task_info.get("judge_rubric"), 500)
        report["task_primary_dimensions"] = primary_dims
        if trace_end:
            report["total_turns"] = trace_end.get("total_turns")
            report["wall_time_s"] = trace_end.get("wall_time_s")

        if settings.get("classify_failures", True):
            classification = llm_classify_failure(
                task_info, grading, trace_end,
                settings["judge_api_key"], settings["judge_base_url"], settings["judge_model_id"],
            )
            report["failure_classification"] = classification

    return trace_filename, report


def write_report_atomically(report: dict, out_path: Path | str) -> None:
    """Publish a single trial report JSON atomically without truncating prior output."""
    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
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
    parser = argparse.ArgumentParser(
        description="Generate per-trial JSON reports from batch evaluation results.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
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

    settings = load_config(args.config, args)

    trace_dir = settings["trace_dir"]
    output_dir = settings["output_dir"]

    # Match only regular filenames and keep skipping hidden traces as glob.glob did.
    trace_files = sorted(
        str(path)
        for path in Path(trace_dir).glob("*.jsonl")
        if path.is_file() and not path.name.startswith(".")
    )
    try:
        trace_files = select_task_traces(trace_files, args.task_id)
    except ValueError as error:
        parser.error(str(error))

    settings["classify_failures"] = not args.no_llm

    # Validate judge config
    if settings["classify_failures"] and not settings["judge_api_key"]:
        print("Error: judge api_key is not configured. Set it via --config YAML or --judge-api-key.", file=sys.stderr)
        sys.exit(1)
    if settings["classify_failures"] and not settings["judge_model_id"]:
        print("Error: judge model_id is not configured. Set it via --config YAML or --judge-model.", file=sys.stderr)
        sys.exit(1)

    os.makedirs(output_dir, exist_ok=True)

    print(f"Found {len(trace_files)} trace files")

    succ_count = 0
    fail_count = 0
    error_count = 0
    llm_ok = 0
    llm_err = 0

    task_info_by_id = index_report_tasks(settings["tasks_dir"], {resolve_task_id(os.path.basename(p)) for p in trace_files})
    for i, trace_path in enumerate(trace_files, 1):
        trace_filename, report = process_one_trace(trace_path, settings, task_info_by_id)

        if report["status"] == "succ":
            succ_count += 1
        elif report["status"] == "fail":
            fail_count += 1
            if settings["classify_failures"]:
                # The exception path also carries key_reason_zh, so only a valid
                # non-error classification counts toward llm_ok.
                if _is_valid_classification(report.get("failure_classification")):
                    llm_ok += 1
                else:
                    llm_err += 1
        else:
            error_count += 1

        out_name = Path(trace_filename).with_suffix(".json").name
        out_path = os.path.join(output_dir, out_name)
        write_report_atomically(report, out_path)

        if i % 20 == 0:
            print(f"  Processed {i}/{len(trace_files)} (succ={succ_count}, fail={fail_count}, err={error_count})")

    print(f"\nDone: {succ_count} succ, {fail_count} fail, {error_count} error")
    if settings["classify_failures"]:
        print(f"LLM classification: {llm_ok} ok, {llm_err} errors")
    else:
        print("LLM classification: disabled (--no-llm)")
    print(f"Reports written to: {output_dir}")


if __name__ == "__main__":
    main()
