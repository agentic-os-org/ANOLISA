#!/usr/bin/env python3
"""Sample Linux process resources and optional AgentSight internal metrics."""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import shutil
import signal
import time
from dataclasses import dataclass
from pathlib import Path

FIELDS = (
    "timestamp",
    "monotonic_timestamp",
    "counter_timestamp",
    "cpu_interval_seconds",
    "input_qps",
    "process_alive",
    "cpu_pct",
    "rss_mb",
    "threads",
    "file_descriptors",
    "active_connections",
    "connection_cache_bytes",
    "channel_length",
    "event_channel_bytes",
    "event_channel_budget_bytes",
    "pending_genai_count",
    "pending_genai_bytes",
    "completion_queue_count",
    "completion_queue_bytes",
    "pending_connection_count",
    "pending_connection_bytes",
    "eviction_count",
    "ring_buffer_dropped",
    "channel_dropped",
    "ffi_dropped",
    "completed",
)
INTERNAL_FIELDS = {
    "connection_cache_bytes",
    "channel_length",
    "event_channel_bytes",
    "event_channel_budget_bytes",
    "pending_genai_count",
    "pending_genai_bytes",
    "completion_queue_count",
    "completion_queue_bytes",
    "pending_connection_count",
    "pending_connection_bytes",
    "eviction_count",
    "ring_buffer_dropped",
    "channel_dropped",
    "completed",
}
PROMETHEUS_FIELDS = {
    "agentsight_connection_cache_bytes": "connection_cache_bytes",
    "agentsight_event_channel_length": "channel_length",
    "agentsight_event_channel_bytes": "event_channel_bytes",
    "agentsight_event_channel_budget_bytes": "event_channel_budget_bytes",
    "agentsight_pending_genai_count": "pending_genai_count",
    "agentsight_pending_genai_bytes": "pending_genai_bytes",
    "agentsight_completion_queue_count": "completion_queue_count",
    "agentsight_completion_queue_bytes": "completion_queue_bytes",
    "agentsight_pending_connection_count": "pending_connection_count",
    "agentsight_pending_connection_bytes": "pending_connection_bytes",
    "agentsight_connection_evictions_total": "eviction_count",
    "agentsight_ring_buffer_dropped_total": "ring_buffer_dropped",
    "agentsight_channel_dropped_total": "channel_dropped",
    "agentsight_events_completed_total": "completed",
}
STOP = False
MIB = 1024 * 1024
GIB = 1024 * MIB
SAFETY_EXIT_CODE = 75
STORAGE_SAFETY_INTERVAL_SECONDS = 10.0


def stop(_: int, __: object) -> None:
    """Stop after the current sample so the CSV remains valid."""
    global STOP
    STOP = True


@dataclass(frozen=True)
class ProcessIdentity:
    """Identify one Linux process lifetime independently of PID recycling."""

    pid: int
    start_ticks: int


def read_process_identity(pid: int) -> ProcessIdentity | None:
    """Read starttime after the final comm delimiter, including unusual names."""
    try:
        text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        fields = text[text.rindex(")") + 2 :].split()
        start_ticks = int(fields[19])
        return ProcessIdentity(pid, start_ticks) if start_ticks >= 0 else None
    except (OSError, IndexError, ValueError):
        return None


def read_status(pid: int) -> dict[str, int]:
    """Read numeric process fields from procfs."""
    values: dict[str, int] = {}
    try:
        text = Path(f"/proc/{pid}/status").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return values
    for line in text.splitlines():
        key, separator, remainder = line.partition(":")
        if not separator:
            continue
        first = remainder.strip().split(maxsplit=1)[0] if remainder.strip() else ""
        if key == "State" and first in {"Z", "X", "x"}:
            return {}
        if key in {"VmRSS", "VmHWM", "VmSize", "Threads"}:
            try:
                values[key] = int(first)
            except ValueError:
                values[key] = 0
    return values


def read_cpu_ticks(pid: int) -> int | None:
    """Return user plus system CPU ticks, or no measurement after a failed read."""
    try:
        text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        fields = text[text.rindex(")") + 2 :].split()
        user, system = int(fields[11]), int(fields[12])
        return user + system if user >= 0 and system >= 0 else None
    except (OSError, IndexError, ValueError):
        return None


def fd_count(pid: int) -> int:
    """Count open descriptors, returning zero after process exit."""
    try:
        return len(list(Path(f"/proc/{pid}/fd").iterdir()))
    except OSError:
        return 0


def socket_count(pid: int) -> int:
    """Count socket descriptors owned by a process."""
    try:
        entries = list(Path(f"/proc/{pid}/fd").iterdir())
    except OSError:
        return 0
    count = 0
    for fd in entries:
        try:
            if fd.is_symlink() and os.readlink(fd).startswith("socket:"):
                count += 1
        except OSError:
            continue
    return count


def read_internal_metrics(path: Path | None) -> dict[str, str]:
    """Read current Prometheus snapshots and legacy ``key=value`` exports."""
    if path is None:
        return {}
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {}
    result: dict[str, str] = {}
    for line in lines:
        fields = line.split()
        # Prometheus text samples may end with an integer millisecond timestamp.
        if len(fields) == 3 and fields[2].removeprefix("-").isdecimal():
            fields.pop()
        if len(fields) == 2 and fields[0].split("{", 1)[0] == "agentsight_ffi_dropped_total":
            try:
                value = float(fields[1])
                if not math.isfinite(value) or value < 0:
                    raise ValueError("FFI drop counters must be finite and non-negative")
                result["ffi_dropped"] = str(float(result.get("ffi_dropped", "0")) + value)
            except ValueError:
                result["ffi_dropped"] = "nan"
            continue
        if len(fields) == 2 and fields[0] in PROMETHEUS_FIELDS:
            result[PROMETHEUS_FIELDS[fields[0]]] = fields[1]
            continue
        key, separator, value = line.partition("=")
        if separator and key in INTERNAL_FIELDS:
            result[key] = value.strip()
    return result


def allocated_size(path: Path) -> int:
    """Return allocated bytes without following links outside the result tree."""
    total = 0
    pending = [path]
    while pending:
        current = pending.pop()
        try:
            entries = list(os.scandir(current))
        except OSError:
            continue
        for entry in entries:
            try:
                stat = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            total += stat.st_blocks * 512
            if entry.is_dir(follow_symlinks=False):
                pending.append(Path(entry.path))
    return total


def available_memory_bytes() -> int | None:
    """Read Linux MemAvailable, which accounts for reclaimable page cache."""
    try:
        lines = Path("/proc/meminfo").read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in lines:
        if line.startswith("MemAvailable:"):
            try:
                return int(line.split()[1]) * 1024
            except (IndexError, ValueError):
                return None
    return None


def safety_violation(
    results_root: Path,
    agent_rss_mb: float | None,
    max_results_gb: int,
    min_free_disk_gb: int,
    min_available_memory_mb: int,
    max_agentsight_rss_mb: int,
    check_storage: bool = True,
) -> dict[str, object] | None:
    """Return an actionable safety record before disk or memory is exhausted."""
    result_bytes = allocated_size(results_root) if check_storage else None
    max_result_bytes = max_results_gb * GIB
    # Stop at 95% so writes between one-second samples cannot cross the hard budget.
    result_stop_bytes = max_result_bytes - max(max_result_bytes // 20, 256 * MIB)
    free_disk_bytes = shutil.disk_usage(results_root).free if check_storage else None
    available_memory = available_memory_bytes()
    checks = (
        (
            result_bytes is not None and result_bytes >= result_stop_bytes,
            "results_budget",
            result_bytes,
            result_stop_bytes,
        ),
        (
            free_disk_bytes is not None and free_disk_bytes < min_free_disk_gb * GIB,
            "free_disk",
            free_disk_bytes,
            min_free_disk_gb * GIB,
        ),
        (
            available_memory is not None and available_memory < min_available_memory_mb * MIB,
            "available_memory",
            available_memory,
            min_available_memory_mb * MIB,
        ),
        (
            agent_rss_mb is not None and agent_rss_mb > max_agentsight_rss_mb,
            "agentsight_rss",
            agent_rss_mb,
            max_agentsight_rss_mb,
        ),
    )
    for failed, reason, observed, limit in checks:
        if failed:
            return {
                "schema_version": 1,
                "reason": reason,
                "observed": observed,
                "limit": limit,
                "results_bytes": result_bytes,
                "free_disk_bytes": free_disk_bytes,
                "available_memory_bytes": available_memory,
                "agentsight_rss_mb": agent_rss_mb,
                "stopped_at_unix": time.time(),
            }
    return None


def _validated_output_path(
    value: str | Path, *, option: str, require_parent: bool
) -> Path:
    """Reject output targets that would only fail once sampling has started.

    A directory passed to ``--output`` raises ``IsADirectoryError`` when the
    CSV handle is opened, and its parent directory must already exist because
    the collector never creates it. ``--safety-output`` is written later by
    ``write_json``, which still creates any missing parent, so only the
    directory case is rejected there.
    """
    path = Path(value)
    if path.is_dir():
        raise SystemExit(f"{option} must be a file path, not a directory: {path}")
    if require_parent and path.parent and not path.parent.is_dir():
        raise SystemExit(f"{option} parent directory does not exist: {path.parent}")
    return path


def write_json(path: Path, value: dict[str, object]) -> None:
    """Atomically save a safety stop record."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(path)


def sample(
    pid: int,
    previous_ticks: int | None,
    previous_time: float,
    input_qps: float,
    metrics: Path | None,
    identity: ProcessIdentity | None = None,
) -> tuple[dict[str, object], int | None, float]:
    """Collect one row and the state needed for the next CPU calculation."""
    now = time.monotonic()
    matches = identity is None or read_process_identity(pid) == identity
    status = read_status(pid) if matches else {}
    alive = bool(status)
    ticks = read_cpu_ticks(pid) if alive else None
    elapsed = max(now - previous_time, 1e-9)
    cpu = (
        (ticks - previous_ticks) / os.sysconf(os.sysconf_names["SC_CLK_TCK"]) / elapsed * 100
        if ticks is not None and previous_ticks is not None and ticks >= previous_ticks
        else None
    )
    row: dict[str, object] = {
        "timestamp": time.time(),
        "monotonic_timestamp": now,
        "cpu_interval_seconds": elapsed,
        "input_qps": input_qps,
        "process_alive": int(alive),
        "cpu_pct": f"{cpu:.3f}" if cpu is not None else "",
        "rss_mb": f"{status['VmRSS'] / 1024:.3f}" if "VmRSS" in status else "",
        "threads": status.get("Threads", ""),
        "file_descriptors": fd_count(pid) if alive else "",
        "active_connections": socket_count(pid) if alive else "",
        "connection_cache_bytes": "",
        "channel_length": "",
        "event_channel_bytes": "",
        "event_channel_budget_bytes": "",
        "pending_genai_count": "",
        "pending_genai_bytes": "",
        "pending_connection_count": "",
        "pending_connection_bytes": "",
        "eviction_count": "",
        "ring_buffer_dropped": "",
        "channel_dropped": "",
        "completed": "",
    }
    row.update(read_internal_metrics(metrics))
    row["counter_timestamp"] = time.monotonic()
    if identity is not None and read_process_identity(pid) != identity:
        # A process can exit and its PID can be reused between procfs reads.
        row["process_alive"] = 0
        for field in ("cpu_pct", "rss_mb", "threads", "file_descriptors", "active_connections"):
            row[field] = ""
        ticks = None
    return row, ticks, now


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pid", type=int, required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--interval", type=float, default=1.0)
    parser.add_argument("--duration", type=float, default=0, help="0 means until signalled")
    parser.add_argument("--input-qps", type=float, default=0)
    parser.add_argument(
        "--start-file", type=Path, help="wait for an agent-load monotonic start barrier"
    )
    parser.add_argument(
        "--metrics-file",
        type=Path,
        help="optional Prometheus or legacy key=value internal metrics snapshot",
    )
    parser.add_argument("--load-pid", type=int, help="load process stopped by a guard")
    parser.add_argument("--results-root", type=Path)
    parser.add_argument("--safety-output", type=Path)
    parser.add_argument("--max-results-gb", type=int, default=30)
    parser.add_argument("--min-free-disk-gb", type=int, default=5)
    parser.add_argument("--min-available-memory-mb", type=int, default=2048)
    parser.add_argument("--max-agentsight-rss-mb", type=int, default=1536)
    args = parser.parse_args()
    if not math.isfinite(args.interval) or args.interval <= 0:
        raise SystemExit("interval must be finite and positive")
    if not math.isfinite(args.duration) or args.duration < 0:
        raise SystemExit("duration must be finite and nonnegative (0 means until signalled)")
    for name in (
        "max_results_gb",
        "min_free_disk_gb",
        "min_available_memory_mb",
        "max_agentsight_rss_mb",
    ):
        if getattr(args, name) <= 0:
            raise SystemExit(f"{name.replace('_', '-')} must be positive")
    safety_values = (args.load_pid, args.results_root, args.safety_output)
    if any(value is not None for value in safety_values) and not all(
        value is not None for value in safety_values
    ):
        raise SystemExit("load-pid, results-root, and safety-output must be provided together")
    if args.load_pid is not None and args.load_pid <= 0:
        raise SystemExit("load-pid must be positive")
    if args.results_root is not None and not args.results_root.is_dir():
        raise SystemExit(f"results-root does not exist: {args.results_root}")
    args.output = _validated_output_path(args.output, option="--output", require_parent=True)
    if args.safety_output is not None:
        args.safety_output = _validated_output_path(
            args.safety_output, option="--safety-output", require_parent=False
        )
    if not Path(f"/proc/{args.pid}").exists():
        raise SystemExit(f"process {args.pid} does not exist")
    identity = read_process_identity(args.pid)
    if identity is None:
        raise SystemExit(f"cannot identify process {args.pid}")
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    if args.start_file is not None:
        baseline_time = time.monotonic()
        baseline_row, _, _ = sample(
            args.pid,
            read_cpu_ticks(args.pid),
            baseline_time,
            args.input_qps,
            args.metrics_file,
            identity,
        )
        deadline = time.monotonic() + 65
        while not args.start_file.exists() and not STOP:
            if time.monotonic() > deadline:
                raise SystemExit("agent load did not publish its start barrier")
            time.sleep(0.05)
        if STOP:
            return 0
        start = json.loads(args.start_file.read_text(encoding="utf-8"))["start"]
        while time.monotonic() < start and not STOP:
            time.sleep(max(0, min(0.05, start - time.monotonic())))
    started = time.monotonic()
    previous_time = started
    previous_ticks = read_cpu_ticks(args.pid)
    last_storage_check: float | None = None
    first_sample = True
    with open(args.output, "w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        writer.writeheader()
        while not STOP and (args.duration <= 0 or time.monotonic() - started < args.duration):
            row, previous_ticks, previous_time = sample(
                args.pid,
                previous_ticks,
                previous_time,
                args.input_qps,
                args.metrics_file,
                identity,
            )
            if first_sample:
                # Establish a baseline without treating startup microseconds as a CPU interval.
                row["cpu_pct"] = ""
                row["cpu_interval_seconds"] = ""
                first_sample = False
            writer.writerow(row)
            handle.flush()
            if (
                args.load_pid is not None
                and args.results_root is not None
                and args.safety_output is not None
            ):
                rss_text = row.get("rss_mb")
                rss_mb = float(rss_text) if rss_text not in (None, "") else None
                now = time.monotonic()
                check_storage = (
                    last_storage_check is None
                    or now - last_storage_check >= STORAGE_SAFETY_INTERVAL_SECONDS
                )
                violation = safety_violation(
                    args.results_root,
                    rss_mb,
                    args.max_results_gb,
                    args.min_free_disk_gb,
                    args.min_available_memory_mb,
                    args.max_agentsight_rss_mb,
                    check_storage,
                )
                if check_storage:
                    last_storage_check = now
                if violation is not None:
                    write_json(args.safety_output, violation)
                    try:
                        os.kill(args.load_pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                    return SAFETY_EXIT_CODE
            time.sleep(args.interval)
        # Include counters published while validation drains the capture queue,
        # including updates after the collector's last periodic sample.
        row, _, _ = sample(
            args.pid, previous_ticks, previous_time, args.input_qps, args.metrics_file, identity
        )
        if first_sample:
            row["cpu_pct"] = ""
            row["cpu_interval_seconds"] = ""
        writer.writerow(row)
        handle.flush()
    # Persist the baseline after sampling so file I/O cannot shorten the measurement window.
    if args.start_file is not None:
        write_json(
            Path(args.output).with_name("metrics-baseline.json"),
            {
                "monotonic_timestamp": baseline_row.get("monotonic_timestamp"),
                "counter_timestamp": baseline_row.get("counter_timestamp"),
                "ring_buffer_dropped": baseline_row.get("ring_buffer_dropped", ""),
                "channel_dropped": baseline_row.get("channel_dropped", ""),
            },
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
