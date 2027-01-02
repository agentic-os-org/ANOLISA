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

"""CSV export for trace analysis results."""

import csv
import errno
import os
import shutil
import stat
import tempfile
from collections.abc import Iterable, Iterator, Sequence
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from hashlib import sha256
from pathlib import Path
from typing import BinaryIO

from swe_runner.trace_extraction.analysis import _usage_samples, analyze_trace_files, validate_trim_ratio
from swe_runner.trace_extraction.helpers import (
    ExtractionError,
    _format_count,
    _format_metric,
    _mean,
    resolve_trace_io_path,
    sanitize_path_component,
)

_DETAIL_COLUMNS: tuple[tuple[str, str], ...] = (
    ("用例ID", "instance_id"),
    ("任务ID", "task_id"),
    ("模型", "model"),
    ("总输入Token数", "total_input_tokens"),
    ("总输出Token数", "total_output_tokens"),
    ("总执行步数", "total_steps"),
)

_SUMMARY_COLUMNS: tuple[tuple[str, str], ...] = (
    ("用例ID", "instance_id"),
    ("执行次数", "execution_count"),
    ("平均执行步骤数", "avg_steps"),
    ("最小执行步骤数", "min_steps"),
    ("最大执行步骤数", "max_steps"),
    ("平均输入Token数", "avg_input_tokens"),
    ("平均输出Token数", "avg_output_tokens"),
    ("平均总Token数", "avg_total_tokens"),
    ("截尾平均输入Token数", "trimmed_avg_input_tokens"),
    ("截尾平均输出Token数", "trimmed_avg_output_tokens"),
    ("截尾平均总Token数", "trimmed_avg_total_tokens"),
    ("最小总Token数", "min_total_tokens"),
    ("最大总Token数", "max_total_tokens"),
)

_METRIC_COLUMNS: tuple[tuple[str, str], ...] = (
    ("用例ID", "instance_id"),
    ("任务ID", "task_id"),
    ("模型", "model"),
    ("总输入Token数", "total_input_tokens"),
    ("总输出Token数", "total_output_tokens"),
    ("总执行步数", "total_steps"),
    ("LLM轮次数", "llm_turn_count"),
    ("缓存读取Token数", "total_cache_read_tokens"),
    ("缓存写入Token数", "total_cache_write_tokens"),
    ("推理Token数", "total_reasoning_tokens"),
    ("模型报告总Token数", "total_reported_tokens"),
    ("最大单轮输入Token数", "max_step_input_tokens"),
    ("最大单轮输出Token数", "max_step_output_tokens"),
    ("工具调用次数", "tool_call_count"),
    ("工具结果次数", "tool_result_count"),
    ("失败工具结果次数", "failed_tool_result_count"),
    ("工具调用分布", "tool_call_counts"),
    ("工具结果分布", "tool_result_counts"),
    ("工具结果字符数", "tool_result_chars"),
    ("工具结果行数", "tool_result_lines"),
    ("工具结果近似Token数", "tool_result_tokens_approx"),
    ("Exec命令次数", "exec_command_count"),
    ("Pytest命令次数", "pytest_command_count"),
    ("GitDiff命令次数", "git_diff_command_count"),
    ("搜索命令次数", "search_command_count"),
    ("文件读取工具次数", "file_read_tool_count"),
    ("文件编辑工具次数", "file_edit_tool_count"),
)

_MODEL_COLUMNS: tuple[tuple[str, str], ...] = (
    ("模型", "model"),
    ("用例数", "instance_count"),
    ("执行次数", "execution_count"),
    ("总输入Token数", "total_input_tokens"),
    ("总输出Token数", "total_output_tokens"),
    ("总Token数", "total_tokens"),
    ("平均输入Token数", "avg_input_tokens"),
    ("平均输出Token数", "avg_output_tokens"),
    ("平均总Token数", "avg_total_tokens"),
    ("平均执行步骤数", "avg_steps"),
)


def _localized_row(row: dict[str, str | int], columns: tuple[tuple[str, str], ...]) -> dict[str, str]:
    localized: dict[str, str] = {}
    for header, key in columns:
        value = row.get(key, "")
        localized[header] = _format_count(value) if isinstance(value, int) else value
    return localized


def _detail_filenames(instance_ids: Iterable[str]) -> dict[str, str]:
    """Reserve existing spellings first, including on case-insensitive filesystems."""
    stems = {key: sanitize_path_component(key) for key in instance_ids}
    # Sanitized stems are ASCII. Leave room for the extension on 255-byte filesystems.
    limit = 255 - len(".csv")
    names: dict[str, str] = {}
    used: set[str] = set()
    for key in sorted(stems, key=lambda k: (k != stems[k], len(stems[k]) > limit, k)):
        stem = stems[key]
        # The sanitizer never emits "~", so a suffix cannot claim a plain ID.
        base = stem[:limit]
        candidate = base
        if candidate.casefold() in used:
            # Inserting another alias must not renumber an existing collision.
            digest = sha256(key.encode("utf-8")).hexdigest()[:12]
            suffix = f"~{digest}"
            candidate = base[: limit - len(suffix)] + suffix
            number = 1
            while candidate.casefold() in used:
                number += 1
                suffix = f"~{digest}-{number}"
                candidate = base[: limit - len(suffix)] + suffix
        used.add(candidate.casefold())
        names[key] = f"{candidate}.csv"
    return names


def _model_summary_rows(per_trace_rows: list[dict[str, str | int]]) -> list[dict[str, str | int]]:
    grouped: dict[str, list[dict[str, str | int]]] = {}
    for row in per_trace_rows:
        grouped.setdefault(str(row["model"]), []).append(row)
    summaries: list[dict[str, str | int]] = []
    for model, rows in sorted(grouped.items()):
        steps, inputs, outputs, totals = _usage_samples(rows)
        summaries.append({
            "model": model,
            "instance_count": len({row["instance_id"] for row in rows}),
            "execution_count": len(rows),
            "total_input_tokens": sum(inputs),
            "total_output_tokens": sum(outputs),
            "total_tokens": sum(totals),
            "avg_input_tokens": _format_metric(_mean(inputs)),
            "avg_output_tokens": _format_metric(_mean(outputs)),
            "avg_total_tokens": _format_metric(_mean(totals)),
            "avg_steps": _format_metric(_mean(steps)),
        })
    return summaries


def write_trace_analysis_csvs(
    trace_root: str | Path,
    output_dir: str | Path,
    trim_ratio: float = 0.1,
    trace_files: Sequence[str | Path] | None = None,
) -> tuple[Path, Path]:
    """Write trace summary CSVs plus a separate detailed trace metrics CSV."""
    return _write_trace_analysis_csvs(trace_root, output_dir, trim_ratio, trace_files, lock_held=False)


def _write_trace_analysis_csvs(
    trace_root: str | Path,
    output_dir: str | Path,
    trim_ratio: float,
    trace_files: Sequence[str | Path] | None,
    *,
    lock_held: bool,
) -> tuple[Path, Path]:
    validate_trim_ratio(trim_ratio)
    output_path = resolve_trace_io_path(output_dir, label="output_dir", expect_dir=True)
    resolved_files: list[Path] | None = None
    resolved_root: str | Path = trace_root
    if trace_files is not None:
        resolved_files = [resolve_trace_io_path(path, label="trace_files", expect_file=True) for path in trace_files]
    else:
        resolved_root = resolve_trace_io_path(trace_root, label="trace_root", expect_dir=True)

    per_trace_rows, per_instance_rows = analyze_trace_files(
        resolved_root,
        trim_ratio=trim_ratio,
        trace_files=resolved_files,
        include_metrics=True,
    )

    try:
        output_path.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=output_path, prefix=".trace-csv-") as temp:
            staged = Path(temp)
            _write_csvs(staged, per_trace_rows, per_instance_rows)
            with nullcontext() if lock_held else trace_export_lock(output_path):
                _publish_csvs(staged, output_path)
    except (OSError, UnicodeError) as exc:
        raise ExtractionError(f"Could not export trace CSVs to {output_path}: {exc}") from exc
    return output_path / "trace_details", output_path / "trace_summary.csv"


@contextmanager
def trace_export_lock(output: Path) -> Iterator[None]:
    """Reserve the report before collection or at publication for saved traces."""
    with ExitStack() as stack:
        try:
            output.mkdir(parents=True, exist_ok=True)
            # Keep the path in place so all writers open the same file.
            lock = stack.enter_context((output / ".trace-export.lock").open("a+b"))
            _lock_csv_publication(lock, output)
        except OSError as exc:
            raise ExtractionError(f"Could not lock trace CSVs in {output}: {exc}") from exc
        yield


def _lock_csv_publication(lock: BinaryIO, output: Path) -> None:
    """Acquire an exclusive, nonblocking lock for this output directory."""
    try:
        if os.name == "nt":
            import msvcrt

            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
            raise ExtractionError(f"Trace CSVs are already being published to {output}; retry after it finishes") from exc
        raise


def _report_csvs(output: Path) -> tuple[Path, Path, Path]:
    return output / "trace_summary.csv", output / "trace_model_summary.csv", output / "trace_metrics/trace_metrics.csv"


def is_trace_csv_output(source: Path, output: Path) -> bool:
    """Publication replaces fixed reports and retires even unselected detail CSVs."""
    source = source.resolve()
    output = output.resolve()
    # resolve() can preserve the input spelling on case-insensitive volumes.
    for report in _report_csvs(output):
        try:
            if source.samefile(report):
                return True
        except FileNotFoundError:
            continue

    details = output / "trace_details"
    if not details.is_dir() or not source.parent.samefile(details):
        return False
    # Publication matches the directory entry, not the spelling supplied to the CLI.
    return any(path.match("*.csv") and source.samefile(path) for path in details.iterdir())


def _check_report_folders(output: Path, *, create: bool) -> None:
    # Linked children can belong to a different report with a different lock.
    for folder in (output / "trace_details", output / "trace_metrics"):
        if create:
            with suppress(FileExistsError):
                folder.mkdir()
        try:
            mode = folder.lstat().st_mode
        except FileNotFoundError:
            if create:
                raise
            continue
        if not stat.S_ISDIR(mode) or folder.is_junction():
            raise OSError(f"Expected a local report directory: {folder}")
        if not create and not os.access(folder, os.W_OK | os.X_OK):
            raise OSError(f"Not a writable report directory: {folder}")


def _existing_csvs(output: Path) -> list[tuple[Path, int]]:
    details = output / "trace_details"
    try:
        prior = [path for path in details.iterdir() if path.match("*.csv")]
    except FileNotFoundError:
        prior = []
    existing = []
    for old in [*prior, *_report_csvs(output)]:
        try:
            mode = old.lstat().st_mode
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(mode) or not os.access(old, os.W_OK):
            raise OSError(f"Not a writable regular CSV: {old}")
        existing.append((old, mode))
    return existing


def check_trace_csv_destinations(output: Path) -> None:
    """Reject existing blockers before the recorder creates numbered traces."""
    try:
        if not os.access(output, os.W_OK | os.X_OK):
            raise OSError(f"Not a writable report directory: {output}")
        _check_report_folders(output, create=False)
        _existing_csvs(output)
    except OSError as exc:
        raise ExtractionError(f"Could not export trace CSVs to {output}: {exc}") from exc


def _publish_csvs(staged: Path, output: Path) -> None:
    """Roll back ordinary publication failures while the writer holds the lock."""
    details = output / "trace_details"
    metrics = output / "trace_metrics"
    _check_report_folders(output, create=True)
    summary, model_summary, metrics_csv = _report_csvs(output)
    # Keep prior files outside the auto-cleaned staging area: if restoration
    # itself fails, never discard the remaining originals.
    with ExitStack() as rollback:
        backup = Path(tempfile.mkdtemp(dir=output, prefix=".trace-csv-backup-"))
        rollback.callback(backup.rmdir)
        for folder in (backup / details.name, backup / metrics.name):
            folder.mkdir()
            rollback.callback(folder.rmdir)

        for old, mode in _existing_csvs(output):
            relative = old.relative_to(output)
            replacement = staged / relative
            if replacement.exists():
                replacement.chmod(mode & 0o777)
            saved = backup / relative
            old.replace(saved)
            rollback.callback(saved.replace, old)

        for source in [
            *(staged / details.name).iterdir(),
            staged / metrics.name / metrics_csv.name,
            staged / model_summary.name,
            staged / summary.name,
        ]:
            destination = output / source.relative_to(staged)
            # Every old report was moved to the backup. A remaining name
            # can alias an unrelated input (case.CSV on a case-insensitive
            # volume, for example). It has no backup to roll back to.
            try:
                destination.lstat()
            except FileNotFoundError:
                pass
            else:
                raise OSError(f"Refusing to replace {destination}. Choose a different --output directory.")
            source.replace(destination)
            rollback.callback(destination.unlink)
        rollback.pop_all()
    shutil.rmtree(backup)


def _write_csvs(
    output_path: Path,
    per_trace_rows: list[dict[str, str | int]],
    per_instance_rows: list[dict[str, str | int]],
) -> None:
    detail_dir = output_path / "trace_details"
    detail_dir.mkdir(parents=True, exist_ok=True)

    grouped_trace_rows: dict[str, list[dict[str, str | int]]] = {}
    for row in per_trace_rows:
        grouped_trace_rows.setdefault(str(row["instance_id"]), []).append(row)

    filenames = _detail_filenames(grouped_trace_rows)
    for instance_id, rows in grouped_trace_rows.items():
        detail_csv = detail_dir / filenames[instance_id]
        with open(detail_csv, "w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(
                f,
                fieldnames=[header for header, _ in _DETAIL_COLUMNS],
            )
            writer.writeheader()
            writer.writerows(_localized_row(row, _DETAIL_COLUMNS) for row in rows)

    per_instance_csv = output_path / "trace_summary.csv"
    with open(per_instance_csv, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=[header for header, _ in _SUMMARY_COLUMNS],
        )
        writer.writeheader()
        writer.writerows(_localized_row(row, _SUMMARY_COLUMNS) for row in per_instance_rows)

    trace_metrics_dir = output_path / "trace_metrics"
    trace_metrics_dir.mkdir(parents=True, exist_ok=True)
    trace_metrics_csv = trace_metrics_dir / "trace_metrics.csv"
    with open(trace_metrics_csv, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=[header for header, _ in _METRIC_COLUMNS],
        )
        writer.writeheader()
        writer.writerows(_localized_row(row, _METRIC_COLUMNS) for row in per_trace_rows)


    with open(output_path / "trace_model_summary.csv", "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=[header for header, _ in _MODEL_COLUMNS])
        writer.writeheader()
        writer.writerows(_localized_row(row, _MODEL_COLUMNS) for row in _model_summary_rows(per_trace_rows))
