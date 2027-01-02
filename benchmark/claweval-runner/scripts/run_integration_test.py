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

"""End-to-end integration test: batch-run tasks -> compare results -> run full pytest suite.

Examples:
    # Default: run first 5 T-tasks (native + ce-runner) + full pytest
    python scripts/run_integration_test.py

    # Specify task type and count
    python scripts/run_integration_test.py --type T --count 3
    python scripts/run_integration_test.py --type M --count 2

    # Select tasks by position range (1-based, inclusive)
    python scripts/run_integration_test.py --type T --range 151-165
    python scripts/run_integration_test.py --type C --range 1-10

    # Range with step (ce-runner mode only)
    python scripts/run_integration_test.py --range 1-100:3 --mode ce-runner

    # All tasks: --range alone selects all types (T+M+C)
    python scripts/run_integration_test.py --range 1-303

    # Explicitly specify ALL types
    python scripts/run_integration_test.py --type ALL --count 0

    # Run ce-runner only (skip native claw-eval)
    python scripts/run_integration_test.py --mode ce-runner

    # Run pytest only (skip task execution)
    python scripts/run_integration_test.py --pytest-only

    # Custom parallelism and timeout
    python scripts/run_integration_test.py --parallel 8 --timeout 900

    # Skip old trace cleanup
    python scripts/run_integration_test.py --no-cleanup
"""

import argparse
import json
import math
import os
import re
import sys
import time
import subprocess
import tempfile
import shutil
from contextlib import suppress
from pathlib import Path

# Allow importing from repo root (for tests/) and scripts/ (for run_task_compare)
_SCRIPT_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SCRIPT_DIR.parent
sys.path.insert(0, str(_REPO_ROOT))
sys.path.insert(0, str(_SCRIPT_DIR))

from report_formatting import (
    count_passed_trials,
    load_batch_results,
    pass_count_bounds,
    pass_estimate_bounds,
    trial_totals,
    unique_batch_fields,
    validate_batch_average,
    validate_batch_wall_time,
    validate_pass_flags,
    validate_pass_rate,
    validate_sum_markers,
    validate_task_grade,
)
from run_task_compare import (
    CLAW_EVAL_DIR,
    _resolve_config,
    _validate_file_path,
    _validate_task_id,
    run_ce_runner_batch,
    run_native_batch,
)

from ce_runner._common import DEFAULT_AGENT_TIMEOUT_S as DEFAULT_TIMEOUT
from tests.helpers import TRACES_DIR

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

DEFAULT_TYPE = "T"
DEFAULT_COUNT = 5
DEFAULT_PARALLEL = 4
DEFAULT_TRIALS = 1


def _configure_stdio() -> None:
    """Keep progress banners printable when stdout/stderr use a legacy encoding."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            with suppress(OSError, ValueError):
                reconfigure(errors="replace")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _discover_tasks(task_type: str | None) -> list[str]:
    """Discover all tasks of the given type from the filesystem.

    Scans claw-eval/tasks/ for directories starting with task_type that
    contain a task.yaml. Returns all tasks when task_type is None.

    Args:
        task_type: Task type prefix (T/M/C), None for all types.

    Returns:
        Sorted list of task IDs.
    """
    tasks_base = CLAW_EVAL_DIR / "tasks"
    if not tasks_base.exists():
        print(f"❌ 任务目录不存在: {tasks_base}", file=sys.stderr)
        sys.exit(1)

    all_tasks = sorted(
        d.name
        for d in tasks_base.iterdir()
        if not d.is_symlink()
        and not (hasattr(d, "is_junction") and d.is_junction())
        and d.is_dir()
        and (task_type is None or d.name.startswith(task_type))
        and not (d / "task.yaml").is_symlink()
        and (d / "task.yaml").is_file()
    )

    type_label = task_type or "ALL"
    if not all_tasks:
        print(f"❌ 未找到 {type_label} 类型任务", file=sys.stderr)
        sys.exit(1)

    return all_tasks


def _select_tasks(task_type: str | None, count: int, range_str: str | None = None, mode: str = "both") -> list[str]:
    """Select tasks of the specified type.

    Priority: range_str > count.

    Args:
        task_type: Task type (T/M/C), None for all types.
        count: Number of tasks, 0 for all.
        range_str: Position range, format ``L-R`` (1-based, inclusive) or
                   ``L-R:S`` (with step, ce-runner mode only),
                   e.g. ``"151-165"`` or ``"1-100:3"``.
        mode: Run mode (native/ce-runner/both).

    Returns:
        List of task IDs.
    """
    all_tasks = _discover_tasks(task_type)
    type_label = task_type or "ALL"

    if range_str:
        m = re.match(r"^(\d+)-(\d+)(?::(\d+))?$", range_str)
        if not m:
            print(f"❌ --range 格式错误: {range_str}（期望 L-R 或 L-R:S，如 1-10 或 1-100:3）", file=sys.stderr)
            sys.exit(1)
        lo, hi = int(m.group(1)), int(m.group(2))
        step = int(m.group(3)) if m.group(3) else 1
        if step > 1 and mode != "ce-runner":
            print(f"❌ --range 步长模式 (L-R:S) 仅在 --mode ce-runner 下支持", file=sys.stderr)
            sys.exit(1)
        if lo < 1 or hi > len(all_tasks) or lo > hi or step < 1:
            print(f"❌ --range {range_str} 越界或参数无效（共 {len(all_tasks)} 个 {type_label} 类型任务）",
                  file=sys.stderr)
            sys.exit(1)
        selected = all_tasks[lo - 1 : hi : step]
        label = f"range {range_str}"
    elif count <= 0:
        selected = all_tasks
        label = "全部"
    else:
        selected = all_tasks[:count]
        label = f"前 {count} 个"

    print(f"📋 从 {len(all_tasks)} 个 {type_label} 类型任务中选择 {len(selected)} 个 ({label}):")
    for i, tid in enumerate(selected, 1):
        print(f"   {i}. {tid}")
    return selected


def _create_temp_tasks_dir(task_ids: list[str]) -> str:
    """Create a temp directory mirroring the claw-eval layout with only the selected tasks.

    Structure:
      /tmp/ce-integ-xxx/
        mock_services/   → symlink to claw-eval/mock_services/
        config/          → symlink to claw-eval/config/
        tasks/           → real dir, containing symlinks to selected task dirs

    This preserves the relative path resolution that claw-eval's ServiceManager
    depends on (cwd = tasks_dir.parent, so mock_services/ must be a sibling of tasks/).

    Returns the path to the tasks/ subdirectory (to be used as --tasks-dir).
    """
    tmpdir = tempfile.mkdtemp(prefix="ce-integ-")
    base = Path(tmpdir)
    try:
        # Symlink sibling directories that claw-eval resolves relative to tasks/../
        for sibling in ("mock_services", "config"):
            src = CLAW_EVAL_DIR / sibling
            if src.exists():
                (base / sibling).symlink_to(src)

        # Create tasks/ subdirectory with symlinks to selected tasks only
        tasks_sub = base / "tasks"
        tasks_sub.mkdir()
        tasks_base = CLAW_EVAL_DIR / "tasks"
        for tid in task_ids:
            src = tasks_base / tid
            dst = tasks_sub / tid
            if src.exists():
                dst.symlink_to(src)
            else:
                print(f"  \u26a0\ufe0f  \u4efb\u52a1\u76ee\u5f55\u4e0d\u5b58\u5728: {src}", file=sys.stderr)

        return str(tasks_sub)
    except BaseException:
        shutil.rmtree(tmpdir, ignore_errors=True)
        raise


def _create_temp_tasks_file(task_ids: list[str]) -> str:
    """Create a temp file listing task IDs, one per line."""
    fd, path = tempfile.mkstemp(prefix="ce-integ-", suffix=".txt")
    with os.fdopen(fd, 'w') as f:
        for tid in task_ids:
            f.write(tid + '\n')
    return path


def _cleanup_old_traces(keep_latest: int = 1):
    """Remove old trace directories, keeping only the latest N."""
    if not TRACES_DIR.exists():
        return

    dirs = sorted(
        [d for d in TRACES_DIR.iterdir() if d.is_dir()],
        key=lambda d: d.stat().st_mtime,
        reverse=True
    )

    if len(dirs) <= keep_latest:
        print(f"ℹ️  已有 {len(dirs)} 个trace目录，无需清理")
        return

    to_remove = dirs[keep_latest:]
    print(f"🧹 清理 {len(to_remove)} 个旧trace目录...")
    for d in to_remove:
        print(f"   删除: {d.name}")
        shutil.rmtree(d)

    print(f"✅ 保留最新 {keep_latest} 个目录")


def _default_config_path() -> str:
    """Return the default claw-eval config path anchored to CLAW_EVAL_DIR."""
    return str(CLAW_EVAL_DIR / "config.yaml")


def _anchor_report_path(report_file: str) -> str:
    """Validate and anchor a pytest report path to the caller's working directory."""
    validated = _validate_file_path(report_file, label="--report")
    # Preserve symlinks while anchoring relative paths before pytest changes cwd.
    return str(Path(validated).absolute())


def _run_pytest(verbose: bool = False, report_file: str | None = None) -> bool:
    """Run the full pytest test suite.

    Args:
        verbose: Whether to show verbose output.
        report_file: Path to the report file.

    Returns:
        True if all tests passed.
    """
    print(f"\n{'='*72}")
    print("  Phase 3: 全量 pytest 测试")
    print(f"{'='*72}")

    cmd = [
        sys.executable, "-m", "pytest",
        "tests/",
        "-v" if verbose else "-q",
        "--tb=short" if verbose else "--tb=no",
        "-rs",  # show skip reasons
    ]

    if report_file is not None:
        report_path = _anchor_report_path(report_file)
        cmd.extend(["--json-report", f"--json-report-file={report_path}"])

    print(f"\n🔍 运行: {' '.join(cmd)}")
    print(f"📂 工作目录: {_REPO_ROOT}")

    try:
        result = subprocess.run(
            cmd,
            cwd=str(_REPO_ROOT),
            timeout=300,  # 5-minute timeout
        )
    except subprocess.TimeoutExpired as error:
        print(f"❌ pytest 超时（{error.timeout:g} 秒）", file=sys.stderr)
        return False

    return result.returncode == 0


def _finite_batch_number(token: str) -> float:
    """Check even unscored fields for non-finite constants and float overflow."""
    value = float(token)
    if not math.isfinite(value):
        raise ValueError("non-finite number in batch artifact")
    return value


def _check_batch_artifacts(
    run_dir: Path, task_ids: list[str], trials: int, *, native: bool = False
) -> bool:
    """Check both required files even if one is missing or malformed."""
    ok = True
    results = run_dir / "batch_results.json"
    task_count = None
    all_key = f"pass_hat_{trials}"
    any_key = f"pass_at_{trials}"
    bounds: dict[str, tuple[int, int]] = {}
    mixed = 0
    pass_ranges: list[tuple[int, int]] = []
    try:
        with results.open(encoding="utf-8-sig") as stream:
            data = load_batch_results(
                stream, parse_constant=_finite_batch_number, reject_overflow=True
            )
        if not isinstance(data, list) or not all(isinstance(row, dict) for row in data):
            raise ValueError("expected a list of task objects")
        # Native substring filtering can select extra tasks.
        requested = set(task_ids)
        seen = set()
        by_id = {}
        for row in data:
            task_id = row["task_id"]
            if not isinstance(task_id, str) or not task_id.strip():
                raise ValueError("expected a non-empty task_id")
            if task_id in seen:
                raise ValueError(f"duplicate task {task_id}")
            seen.add(task_id)
            if task_id in requested:
                by_id[task_id] = row
        task_count = len(seen)
        # Only an absent or null verdict can still go either way. Check
        # the requested rows before computing bounds for either backend.
        requested_rows = list(by_id.values())
        validate_pass_flags(requested_rows)
        trial_totals(requested_rows)
        for task_id in task_ids:
            if task_id not in by_id:
                raise ValueError(f"missing task {task_id}")
            row = by_id[task_id]
            entries = row.get("trials", [])
            if len(entries) != trials:
                raise ValueError(f"{task_id}: expected {trials} trials")
            # Native successes omit the number and native errors count from
            # zero. ce-runner numbers from one. Keep legacy unnumbered rows.
            numbers = set()
            first = 0 if native else 1
            for entry in entries:
                if "trial" not in entry:
                    continue
                number = entry["trial"]
                if type(number) is not int or not first <= number < first + trials:
                    raise ValueError(f"{task_id}: invalid trial number {number!r}")
                if number in numbers:
                    raise ValueError(f"{task_id}: duplicate trial {number}")
                numbers.add(number)
            if not native and numbers and len(numbers) != trials:
                raise ValueError(f"{task_id}: incomplete trial numbering")
            if not native and "error" in row:
                # One explicitly error-free attempt rules out a task error.
                # A missing field proves neither success nor failure.
                if row["error"]:
                    conflict = any("error" in t and not t["error"] for t in entries)
                else:
                    conflict = all(t.get("error") for t in entries)
                if conflict:
                    raise ValueError(f"{task_id}: task error disagrees with trials")
        if not native:
            # A task error covers every attempt, even if the trial rows omit it.
            errors = sum(
                1
                for row in by_id.values()
                if row.get("error") or any(t.get("error") for t in row["trials"])
            )
            bounds["errored"] = (errors, errors + task_count - len(by_id))
        print(f"   ✅ {results.name}: {len(task_ids)} 个预期任务，trials={trials}")
    except (OSError, ValueError, KeyError, TypeError, RecursionError) as error:
        print(f"   ❌ {results}: {error}")
        ok = False

    summary = run_dir / "batch_summary.json"
    try:
        data = json.loads(
            summary.read_text(encoding="utf-8-sig"),
            object_pairs_hook=unique_batch_fields,
            parse_constant=_finite_batch_number,
            parse_float=_finite_batch_number,
        )
        if not isinstance(data, dict) or all_key not in data:
            raise ValueError(f"expected a summary object containing {all_key}")
        for key, expected in (("tasks", task_count), ("total_tasks", task_count), ("trials_per_task", trials)):
            if key in data and expected is not None and (type(data[key]) is not int or data[key] != expected):
                raise ValueError(f"{key} must match the expected count of {expected}")
        if ok:
            # Only current ce-runner batches use the runner's pass estimators.
            check_estimates = not native and data.get("trial_score_sum") == "fsum"
            # Extra native tasks and missing verdicts can still pass or fail.
            min_any = min_all = 0
            max_any = max_all = task_count - len(by_id)
            pass_ranges = [(0, trials)] * (task_count - len(by_id))
            for row in by_id.values():
                confirmed = possible = 0
                if not row.get("error"):
                    for entry in row["trials"]:
                        if not entry.get("error"):
                            confirmed += entry.get("passed") is True
                            possible += entry.get("passed") is not False
                elif check_estimates and count_passed_trials(row["trials"]):
                    # Match analyze.py: a task error cannot fill in a missing
                    # trial error if that would erase a reported pass.
                    raise ValueError(f"{row['task_id']}: task error disagrees with trials")
                if check_estimates:
                    confirmed, possible = pass_estimate_bounds(row, trials, confirmed, possible)
                pass_ranges.append((confirmed, possible))
                min_any += confirmed > 0
                max_any += possible > 0
                min_all += confirmed == trials
                max_all += possible == trials
                mixed += confirmed > 0 and possible < trials
            bounds[all_key] = (min_all, max_all)
            bounds[any_key] = (min_any, max_any)
        keys = [all_key, any_key] if any_key in data else [all_key]
        if not native and "errored" in data:
            keys.append("errored")
        for key in keys:
            count = data[key]
            if type(count) is not int or count < 0:
                raise ValueError(f"{key} must be a nonnegative task count")
            if task_count is not None and count > task_count:
                raise ValueError(f"{key} exceeds the {task_count} recorded tasks")
            if key in bounds:
                low, high = bounds[key]
                if not low <= count <= high:
                    raise ValueError(
                        f"{key}={count} contradicts recorded trials (expected {low}..{high})"
                    )
        if ok and not native and data.get("trial_score_sum") == "fsum":
            # A correct batch mean can hide grades swapped between tasks.
            for row in by_id.values():
                validate_task_grade(row)
        if any_key in data:
            # A mixed task contributes to pass_at only, even when other
            # tasks have unknown outcomes. A single attempt cannot be mixed.
            difference = data[any_key] - data[all_key]
            if difference < mixed or (trials == 1 and difference != 0):
                raise ValueError(
                    f"{any_key}={data[any_key]} and {all_key}={data[all_key]} "
                    "cannot describe the same trials"
                )
        if ok and pass_ranges and "mean_pass_at_1" in data:
            low, high = pass_count_bounds(
                pass_ranges, trials, data.get(any_key), data[all_key]
            )
            validate_pass_rate(
                data["mean_pass_at_1"], len(pass_ranges) * trials, low, high
            )
            keys.append("mean_pass_at_1")
        marked = not native and validate_sum_markers(data)
        if ok and not native and (marked or "mean_pass_at_1" in data):
            # Unlike the batch score, elapsed time includes failed attempts.
            # Keep file order even when the CLI requests tasks in another order.
            times = [row["trials"] for row in by_id.values()]
            verified_time = validate_batch_wall_time(
                data, times, complete=task_count == len(by_id)
            )
            if verified_time is not None:
                keys.append("total_wall_time_s")
        # Never infer the batch score from just the requested subset.
        if ok and marked and task_count == len(by_id) and "avg_score" in data:
            # A task error means every attempt errored, even if the
            # individual diagnostics are missing from the archive.
            groups = [row["trials"] for row in by_id.values() if not row.get("error")]
            if validate_batch_average(data, groups, len(groups) * trials):
                keys.append("avg_score")
        print(f"   ✅ {summary.name}: {', '.join(keys)}")
    except (OSError, OverflowError, ValueError, RecursionError) as error:
        print(f"   ❌ {summary}: {error}")
        ok = False
    return ok


def _print_summary(
    phase1_ok: bool | None, phase2_ok: bool | None, phase3_ok: bool | None, elapsed: float
) -> bool:
    """Report skipped phases separately from the ones that actually passed."""

    def outcome(value: bool | None) -> str:
        if value is None:
            return "⏭️ 跳过"
        return "✅ 通过" if value else "❌ 失败"

    print(f"\n{'='*72}")
    print("  📊 集成测试总结")
    print(f"{'='*72}")
    print(f"  Phase 1 (批量执行):   {outcome(phase1_ok)}")
    print(f"  Phase 2 (产物检查):   {outcome(phase2_ok)}")
    print(f"  Phase 3 (全量测试):   {outcome(phase3_ok)}")
    print(f"  总耗时:               {elapsed:.1f}s")
    print(f"{'='*72}")

    ran = [ok for ok in (phase1_ok, phase2_ok, phase3_ok) if ok is not None]
    all_ok = bool(ran) and all(ran)
    if all_ok:
        print("\n🎉 全部通过！" if len(ran) == 3 else "\n🎉 已执行阶段全部通过！")
    else:
        print("\n❌ 存在失败项，请检查上方输出")

    return all_ok



# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    _configure_stdio()
    parser = argparse.ArgumentParser(
        description="一键完整集成测试：批量运行任务 → 对比结果 → 执行全量pytest测试",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
使用示例:
  # 默认：运行前5个T任务 + 全量pytest
  %(prog)s

  # 运行3个T任务（不运行pytest）
  %(prog)s --type T --count 3 --no-pytest

  # 按位置范围选取 T 任务 151~165
  %(prog)s --type T --range 151-165 --mode ce-runner

  # 直接指定一或多个 task_id（回归/单 task 跳跑）
  %(prog)s --tasks-string T091_pinbench_humanize_blog --mode ce-runner --no-pytest
  %(prog)s --tasks-string T003zh,T004 --trials 2 --no-pytest

  # 运行2个M任务 + ce-runner only
  %(prog)s --type M --count 2 --mode ce-runner

  # 运行前 3 个 C 任务 + 详细输出
  %(prog)s --type C --count 3 --verbose

  # 仅执行pytest（跳过任务运行）
  %(prog)s --pytest-only

  # 清理旧trace + 并行8个
  %(prog)s --cleanup --parallel 8
        """,
    )

    # Task selection
    parser.add_argument("--type", choices=["T", "M", "C", "ALL"],
                        help=f"任务类型，ALL 表示全部类型 (默认: {DEFAULT_TYPE})")
    parser.add_argument("--count", type=int,
                        help=f"该类型的任务数量（0=全部，默认: {DEFAULT_COUNT}）。与 --range 互斥")
    parser.add_argument("--range", dest="range_str", default=None,
                        help="按位置范围选取任务，格式 L-R（1-based 闭区间）或 L-R:S（带步长），"
                             "如 '151-165' 或 '1-100:3'。步长模式仅 --mode ce-runner 下支持。"
                             "覆盖 --count。"
                             "当单独使用 --range 而不指定 --type 时自动选取全部类型")
    parser.add_argument("--tasks-string", dest="tasks_string", default=None,
                        help="按 task_id 直接指定一个或多个任务，逗号分隔，"
                             "如 'T091_pinbench_humanize_blog' 或 'T003zh,T004'。"
                             "与 --type/--count/--range 互斥；用于回归或单 task 跳跑")

    # Execution mode
    parser.add_argument("--mode", choices=["native", "ce-runner", "both"],
                        default="both",
                        help="运行模式 (默认: both)")
    parser.add_argument("--parallel", type=int, default=DEFAULT_PARALLEL,
                        help=f"并行数 (默认: {DEFAULT_PARALLEL})")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT,
                        help=f"单任务超时秒数 (默认: {DEFAULT_TIMEOUT})")
    parser.add_argument("--trials", type=int, default=DEFAULT_TRIALS,
                        help=f"每任务重复次数 (默认: {DEFAULT_TRIALS}，同 task 内 trials 串行执行)")
    parser.add_argument("--sandbox", action="store_true", default=True,
                        help="使用沙盒模式 (默认)")
    parser.add_argument("--config", default=None,
                        help="配置文件路径 (默认: claw-eval/config.yaml)")

    # Advanced options
    parser.add_argument("--cleanup", action="store_true",
                        help="运行前清理旧trace目录")
    parser.add_argument("--no-cleanup", action="store_false", dest="cleanup",
                        help="不清理旧trace (默认)")
    parser.add_argument("--keep-traces", type=int, default=1,
                        help="清理时保留最新的N个trace目录 (默认: 1)")
    test_mode = parser.add_mutually_exclusive_group()
    test_mode.add_argument("--no-pytest", action="store_true", help="跳过pytest测试")
    test_mode.add_argument("--pytest-only", action="store_true", help="仅执行pytest，跳过任务运行")
    parser.add_argument("--verbose", action="store_true",
                        help="pytest详细输出")
    parser.add_argument("--report", type=str, default=None,
                        help="pytest报告文件路径 (JSON格式)")

    args = parser.parse_args()

    # Explicit empty selectors must never fall back to the default batch.
    if args.range_str is not None and not args.range_str.strip():
        parser.error("--range 不能为空")
    if args.count is not None and args.count < 0:
        parser.error("--count 必须为非负整数（0 表示全部）")
    if args.parallel < 1:
        parser.error("--parallel 必须为正整数")
    if args.timeout < 1:
        parser.error("--timeout 必须为正整数")
    if args.trials < 1:
        parser.error("--trials 必须为正整数")
    if args.keep_traces < 0:
        parser.error("--keep-traces 必须为非负整数")
    try:
        config_arg = _default_config_path() if args.config is None else args.config
        resolved_config = _resolve_config(config_arg)
        report_file = _validate_file_path(args.report, label="--report") if args.report is not None else None
    except ValueError as error:
        parser.error(str(error))

    if report_file and resolved_config and not args.no_pytest:
        # _run_pytest() anchors relative report paths to the caller's working directory.
        target = Path(report_file).absolute()
        try:
            if target.resolve() == Path(resolved_config) or target.samefile(resolved_config):
                parser.error("--report would overwrite --config")
        except FileNotFoundError:
            pass  # A new report has no file identity yet.
        except (OSError, RuntimeError) as error:
            parser.error(f"cannot compare --report with --config: {error}")

    total_start = time.time()

    # =====================================================================
    # Phase 0: Preparation
    # =====================================================================
    print(f"\n{'='*72}")
    print("  🚀 一键完整集成测试")
    print(f"{'='*72}")

    # Select tasks: --tasks-string takes priority, mutually exclusive with --type/--count/--range
    if args.tasks_string is not None:
        if args.type is not None or args.count is not None or args.range_str:
            print("❌ --tasks-string 与 --type/--count/--range 互斥", file=sys.stderr)
            sys.exit(1)
        requested = [n.strip() for n in args.tasks_string.split(",") if n.strip()]
        if not requested:
            print("❌ --tasks-string 为空", file=sys.stderr)
            sys.exit(1)
        try:
            for tid in requested:
                _validate_task_id(tid, label="--tasks-string")
        except ValueError as error:
            parser.error(str(error))
        if len(set(requested)) != len(requested):
            parser.error("--tasks-string 包含重复任务，请使用 --trials 重复执行")
        all_tasks = set(_discover_tasks(None))
        missing = [t for t in requested if t not in all_tasks]
        if missing:
            print(f"❌ --tasks-string 包含未知任务: {', '.join(missing)}", file=sys.stderr)
            sys.exit(1)
        task_ids = requested
        print(f"📋 按 --tasks-string 选择 {len(task_ids)} 个任务:")
        for i, tid in enumerate(task_ids, 1):
            print(f"   {i}. {tid}")
    elif args.pytest_only:
        # A tests-only checkout does not need the external task corpus.
        task_ids = []
    else:
        # A range spans all types only when the caller omitted --type.
        task_type = args.type or ("ALL" if args.range_str else DEFAULT_TYPE)
        count = DEFAULT_COUNT if args.count is None else args.count
        task_ids = _select_tasks(
            None if task_type == "ALL" else task_type, count, range_str=args.range_str, mode=args.mode
        )
    if not args.pytest_only and not task_ids:
        print("❌ 未选择任何任务", file=sys.stderr)
        sys.exit(1)

    # Cleanup old traces
    if args.cleanup:
        try:
            _cleanup_old_traces(keep_latest=args.keep_traces)
        except OSError as error:
            print(f"❌ 无法清理旧 trace：{error}", file=sys.stderr)
            sys.exit(1)

    # =====================================================================
    # Phase 1: Batch task execution
    # =====================================================================
    phase1_ok = None if args.pytest_only else True
    batch_traces: dict[str, dict[str, Path | None]] = {}

    if not args.pytest_only:
        print(f"\n{'='*72}")
        print(f"  Phase 1: 批量执行任务 ({len(task_ids)} 个)")
        print(f"{'='*72}")

        run_native_mode = args.mode in ("native", "both")
        run_ce_mode = args.mode in ("ce-runner", "both")

        # --- Native claw-eval ---
        if run_native_mode:
            print(f"\n📦 运行原生 claw-eval (并行={args.parallel})...")
            tmp_tasks_dir = _create_temp_tasks_dir(task_ids)
            t0 = time.time()
            try:
                native_map = run_native_batch(
                    task_ids=task_ids,
                    config=resolved_config,
                    sandbox=args.sandbox,
                    timeout=args.timeout,
                    parallel=args.parallel,
                    trials=args.trials,
                    tasks_dir=tmp_tasks_dir,
                )
            finally:
                # tmp_tasks_dir is .../tasks/; remove the parent temp root
                shutil.rmtree(Path(tmp_tasks_dir).parent, ignore_errors=True)
            native_elapsed = time.time() - t0

            batch_traces["native"] = native_map
            for tid, path in native_map.items():
                status = "✅" if path else "❌"
                print(f"   {status} {tid}: {path.name if path else '失败'}")

            print(f"⏱️  原生耗时: {native_elapsed:.1f}s")

            # Check for failures
            native_failures = [tid for tid in task_ids if native_map.get(tid) is None]
            if native_failures:
                print(f"⚠️  原生失败: {', '.join(native_failures)}")
                phase1_ok = False

        # --- ce-runner ---
        if run_ce_mode:
            print(f"\n🏃 运行 ce-runner (并行={args.parallel})...")
            tmp_tasks_file = _create_temp_tasks_file(task_ids)
            t0 = time.time()
            try:
                ce_map = run_ce_runner_batch(
                    task_ids=task_ids,
                    config=resolved_config,
                    sandbox=args.sandbox,
                    timeout=args.timeout,
                    parallel=args.parallel,
                    trials=args.trials,
                    tasks_file=tmp_tasks_file,
                )
            finally:
                os.unlink(tmp_tasks_file)
            ce_elapsed = time.time() - t0

            batch_traces["ce-runner"] = ce_map
            for tid, path in ce_map.items():
                status = "✅" if path else "❌"
                print(f"   {status} {tid}: {path.name if path else '失败'}")

            print(f"⏱️  ce-runner耗时: {ce_elapsed:.1f}s")

            # Check for failures
            ce_failures = [tid for tid in task_ids if ce_map.get(tid) is None]
            if ce_failures:
                print(f"⚠️  ce-runner失败: {', '.join(ce_failures)}")
                phase1_ok = False

        # --- Comparison summary ---
        print(f"\n{'─'*72}")
        print("  执行对比总结")
        print(f"{'─'*72}")
        print(f"  {'任务':<40s} {'原生':<10s} {'ce-runner':<12s}")
        print(f"  {'─'*40} {'─'*10} {'─'*12}")

        for tid in task_ids:
            native_ok = "✅" if batch_traces.get("native", {}).get(tid) else "❌"
            ce_ok = "✅" if batch_traces.get("ce-runner", {}).get(tid) else "❌"
            native_label = native_ok if run_native_mode else "-"
            ce_label = ce_ok if run_ce_mode else "-"
            print(f"  {tid:<40s} {native_label:<10s} {ce_label:<12s}")
    else:
        print("\n⏭️  跳过任务执行 (--pytest-only)")

    # =====================================================================
    # Phase 2: Output artifact checks
    # =====================================================================
    phase2_ok = None if args.pytest_only else True

    if not args.pytest_only:
        print(f"\n{'='*72}")
        print("  Phase 2: 产物格式检查")
        print(f"{'='*72}")

        # Each backend writes one batch alongside its task traces. The shared
        # trace root can also contain newer runs from other invocations.
        for mode, traces in batch_traces.items():
            paths = [traces.get(tid) for tid in task_ids]
            if any(path is None for path in paths):
                print(f"\n❌ {mode}: 缺少任务 trace，无法确定批次目录")
                phase2_ok = False
                continue
            run_dirs = {path.parent for path in paths if path is not None}
            if len(run_dirs) != 1:
                print(f"\n❌ {mode}: 任务 trace 来自不同批次目录")
                phase2_ok = False
                continue

            run_dir = run_dirs.pop()
            print(f"\n📁 {mode} trace 目录: {run_dir.name}")
            if not _check_batch_artifacts(run_dir, task_ids, args.trials, native=mode == "native"):
                phase2_ok = False
    else:
        print("\n⏭️  跳过产物检查 (--pytest-only)")

    # =====================================================================
    # Phase 3: Full pytest suite
    # =====================================================================
    if args.no_pytest:
        print("\n⏭️  跳过pytest测试 (--no-pytest)")
        phase3_ok = None
    else:
        if not args.pytest_only:
            # Only a batch may have restarted the gateway during cleanup.
            stabilise_wait = 10
            print(f"\n⏳ 等待 {stabilise_wait}s 让 gateway 稳定...")
            time.sleep(stabilise_wait)
        phase3_ok = _run_pytest(
            verbose=args.verbose,
            report_file=report_file,
        )

    # =====================================================================
    # Final summary
    # =====================================================================
    total_elapsed = time.time() - total_start
    all_ok = _print_summary(phase1_ok, phase2_ok, phase3_ok, total_elapsed)

    sys.exit(0 if all_ok else 1)


if __name__ == "__main__":
    main()
