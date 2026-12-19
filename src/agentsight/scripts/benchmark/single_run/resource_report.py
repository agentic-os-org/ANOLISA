"""Report load-window RSS and CPU, with separate response-drain measurements."""

from __future__ import annotations

import csv
import json
import math
from pathlib import Path
from typing import Any

from benchmark_stats import numeric, percentile
from check_resource_limits import LIMITS
from collect_metrics import read_internal_metrics


def _read_json_object(path: Path) -> tuple[dict[str, Any], bool]:
    """Read an optional JSON object; flag existing unreadable, corrupt, or non-object files."""
    if not path.exists():
        return {}, False
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return {}, True
    if not isinstance(value, dict):
        return {}, True
    return value, False


def read_json(path: Path) -> dict[str, Any]:
    """Read an optional completed artifact; absent or invalid artifacts return {}."""
    data, _ = _read_json_object(path)
    return data


def resource_stats(rows: list[dict[str, str]], start: float, end: float) -> dict[str, Any]:
    """Weight CPU by interval overlap; RSS peaks remain sampled point measurements."""
    rss: list[float] = []
    cpu: list[float] = []
    cpu_seconds = covered = 0.0
    complete = True
    rss_complete = True
    previous_end: float | None = None
    for index, row in enumerate(rows):
        timestamp = numeric(row.get("monotonic_timestamp"))
        if timestamp is None:
            complete = False
            rss_complete = False
            continue
        value = numeric(row.get("rss_mb"))
        if start <= timestamp < end:
            if value is not None and value >= 0:
                rss.append(value)
            else:
                # A missing peak cannot be inferred from the remaining points.
                rss_complete = False
        interval = numeric(row.get("cpu_interval_seconds"))
        if interval is None or interval <= 0:
            # The initial RSS sample establishes the CPU baseline and has no interval.
            if index != 0 or row.get("cpu_pct") or row.get("cpu_interval_seconds"):
                complete = False
            continue
        interval_start = max(timestamp - interval, start)
        interval_end = min(timestamp, end)
        overlap = interval_end - interval_start
        if overlap <= 0:
            continue
        if previous_end is not None:
            # Collector timestamps can round at float precision; larger overlap
            # is repeated evidence and must not satisfy the coverage gate.
            if interval_start < previous_end - 1e-6:
                complete = False
                continue
            interval_start = max(interval_start, previous_end)
            overlap = interval_end - interval_start
            if overlap <= 0:
                complete = False
                continue
        value = numeric(row.get("cpu_pct"))
        if value is None or value < 0:
            complete = False
            continue
        cpu.append(value)
        cpu_seconds += value / 100 * overlap
        covered += overlap
        previous_end = interval_end
    return {
        "rss_average_mib": sum(rss) / len(rss) if rss else None,
        "rss_peak_mib": max(rss) if rss else None,
        "samples": len(rss),
        "rss_samples_valid": rss_complete and bool(rss),
        "cpu_average_pct": cpu_seconds / covered * 100 if covered else None,
        "cpu_p95_pct": percentile(cpu),
        "cpu_peak_pct": max(cpu) if cpu else None,
        "cpu_seconds": cpu_seconds if cpu else None,
        "cpu_samples": len(cpu),
        "cpu_measurement_seconds": covered,
        "cpu_samples_valid": complete and bool(cpu),
    }


DROP_PHASES = ("before_load", "load", "tail", "unattributed")


def counter_phase_deltas(
    rows: list[dict[str, str]],
    key: str,
    start: float | None,
    end: float | None,
    final: float | None,
    baseline: float | None,
    baseline_timestamp: float | None,
) -> dict[str, float]:
    """Split cumulative counters by sample phase; resets stay gated as unattributed."""
    phases = {phase: 0.0 for phase in DROP_PHASES}
    previous = baseline if baseline is not None and baseline >= 0 else 0.0
    if previous > 0:
        if (
            baseline_timestamp is not None
            and start is not None
            and baseline_timestamp < start
        ):
            phases["before_load"] = previous
        else:
            phases["unattributed"] = previous
    for row in rows:
        value = numeric(row.get(key))
        if value is None or value < 0:
            continue
        timestamp = numeric(
            row.get("counter_timestamp", row.get("monotonic_timestamp"))
        )
        if timestamp is None or start is None or end is None:
            phase = "unattributed"
        elif timestamp < start:
            phase = "before_load"
        elif timestamp < end:
            phase = "load"
        else:
            phase = "tail"
        if value < previous:
            phases["unattributed"] = max(1.0, phases["unattributed"] + value)
        else:
            phases[phase] += value - previous
        previous = value
    if final is not None and final >= 0:
        if final < previous:
            phases["unattributed"] = max(1.0, phases["unattributed"] + final)
        else:
            phases["tail"] += final - previous
    return phases


def drops_require_failure(probe_drop_phases: dict[str, dict[str, float]]) -> bool:
    """Only pre-load drops are informational; every other attribution remains fatal."""
    return any(
        phases[phase] > 0
        for phases in probe_drop_phases.values()
        for phase in ("load", "tail", "unattributed")
    )


def _counts_agree(capture: dict[str, Any], sent: int) -> bool:
    if type(sent) is not int or sent <= 0:
        return False
    # make_report uses len(expected) or 1, which equals sent for positive loads.
    previous = sent
    for field, ratio in (
        ("matched", "match_ratio"),
        ("complete", "completeness_ratio"),
        ("token_correct", "token_accuracy"),
    ):
        value = capture.get(ratio)
        check_ratio = ratio != "match_ratio" or (field in capture and ratio in capture)
        if check_ratio and type(value) not in (int, float):
            return False
        if field in capture:
            count = capture[field]
            if type(count) is not int or not 0 <= count <= previous:
                return False
            # make_report uses the same division and Python JSON preserves the float.
            if check_ratio and value != count / sent:
                return False
            previous = count
        # Older artifacts can carry ratios without the corresponding counts.
        elif check_ratio and not 0 <= value <= previous / sent:
            return False
    return True


def summarize(directory: Path, source: dict[str, Any]) -> dict[str, Any]:
    """Gate load-window resources on both capture correctness and usable CPU samples."""
    source = source if isinstance(source, dict) else {}
    worker = read_json(directory / "worker-result.json")
    load, load_invalid = _read_json_object(directory / "agent-summary.json")
    if load_invalid:
        load = {"invalid": True}
    capture, capture_invalid = _read_json_object(directory / "report.json")
    if capture_invalid:
        capture = {"invalid": True}
    safety_stop, safety_stop_invalid = _read_json_object(directory / "safety-stop.json")
    if safety_stop_invalid:
        safety_stop = {"reason": "invalid safety-stop artifact"}
    rows: list[dict[str, str]] = []
    evictions: list[float] = []
    alive: list[bool] = []
    drop_samples: dict[str, list[float]] = {
        "ring_buffer_dropped": [],
        "channel_dropped": [],
    }
    final_metrics = read_internal_metrics(directory / "internal-metrics.prom")
    baseline_metrics, baseline_invalid = _read_json_object(directory / "metrics-baseline.json")
    invalid_counters: set[str] = set(drop_samples) if baseline_invalid else set()
    for key in drop_samples:
        value = numeric(final_metrics.get(key))
        if value is not None and value >= 0:
            drop_samples[key].append(value)
        elif key in final_metrics:
            invalid_counters.add(key)
        baseline = numeric(baseline_metrics.get(key))
        if baseline is not None and baseline >= 0:
            drop_samples[key].append(baseline)
        elif baseline_metrics.get(key) not in (None, ""):
            invalid_counters.add(key)
    counter_samples = {"eviction_count": evictions, **drop_samples}
    metrics = directory / "metrics.csv"
    if metrics.exists():
        with metrics.open(newline="") as handle:
            rows = list(csv.DictReader(handle))
            for row in rows:
                alive.append(row.get("process_alive") == "1")
                for key, values in counter_samples.items():
                    if row.get(key):
                        value = numeric(row[key])
                        if value is None or value < 0:
                            invalid_counters.add(key)
                        else:
                            values.append(value)
    window = read_json(directory / "agents/start.json")
    start, end = numeric(window.get("start")), numeric(window.get("end"))
    window_valid = start is not None and end is not None and end > start
    probe_drop_phases = {
        key: counter_phase_deltas(
            rows,
            key,
            start,
            end,
            numeric(final_metrics.get(key)),
            numeric(baseline_metrics.get(key)),
            numeric(baseline_metrics.get("counter_timestamp")),
        )
        for key in drop_samples
    }
    resources = resource_stats(rows, start, end) if window_valid else resource_stats([], 0, 0)
    tail = resource_stats(rows, end, math.inf) if window_valid else None
    average, peak = resources["rss_average_mib"], resources["rss_peak_mib"]
    resource_error = None
    if not window_valid:
        resource_error = "missing or invalid load measurement window"
    elif invalid_counters:
        resource_error = "invalid internal counter samples: " + ", ".join(sorted(invalid_counters))
    elif not resources["rss_samples_valid"] or not resources["cpu_samples_valid"]:
        resource_error = "missing or invalid RSS/CPU samples in the load window"
    elif resources["cpu_measurement_seconds"] < (end - start) * 0.95:
        resource_error = "CPU samples cover less than 95% of the load window"
    raw_total = worker.get("host_memory_mib")
    total_mib = numeric(raw_total)
    total = raw_total if total_mib is not None and total_mib >= 0 else None
    load_status = "PASS" if load.get("passed") is True else "FAIL" if load else "UNVERIFIED"
    probe_drops = {
        key: max(values) if values else None for key, values in drop_samples.items()
    }
    events_dropped = drops_require_failure(probe_drop_phases)
    sent = capture.get("sent")
    conflicts = capture.get("conflicts")
    quality = {}
    for key in ("completeness_ratio", "token_accuracy"):
        value = capture.get(key)
        quality[key] = numeric(value) if type(value) in (int, float) else None
    capture_ok = (
        type(sent) is int
        and sent > 0
        and type(conflicts) is int
        and conflicts == 0
        and all(value is not None and 0.999 <= value <= 1 for value in quality.values())
        and _counts_agree(capture, sent)
        and not events_dropped
        and not invalid_counters.intersection(drop_samples)
    )
    capture_status = (
        "FAIL"
        if worker.get("capture_ready") is False
        else "PASS" if capture_ok else "FAIL" if capture or events_dropped else "UNVERIFIED"
    )
    ffi = read_json(directory / "ffi-consumer.json") if source.get("mode") == "ffi" else None
    ffi_error = None
    if ffi is not None:
        clients_ready, clients_ready_invalid = _read_json_object(directory / "clients-ready.json")
        request_ids = clients_ready.get("request_ids", [])
        clients_ready_bad = clients_ready_invalid or not isinstance(request_ids, list)
        preflight_count = 0 if clients_ready_bad else len(request_ids)
        expected = (sent if type(sent) is int and sent > 0 else 0) + preflight_count
        llm_events = ffi.get("llm_events", 0)
        if ffi.get("completed") is not True or worker.get("trace_returncode") != 0:
            ffi_error = "FFI consumer did not finish successfully"
        elif clients_ready_bad:
            ffi_error = "invalid clients-ready artifact"
        elif type(llm_events) is not int or llm_events < expected or expected == 0:
            ffi_error = f"FFI consumer received {llm_events}/{expected} LLM events (including preflight)"
        elif not final_metrics:
            ffi_error = "missing final FFI pipeline metrics"
        elif numeric(final_metrics.get("ffi_dropped", "0")) != 0:
            ffi_error = "FFI consumer queue dropped events"
    valid = (
        worker.get("status") == "complete"
        and worker.get("returncode") == 0
        and worker.get("trace_survived") is True
        and resource_error is None
        and alive
        and all(alive)
        and load_status == capture_status == "PASS"
        and not safety_stop
        and ffi_error is None
    )
    capture_counts = {}
    for key in (
        "sent",
        "matched",
        "complete",
        "missing_count",
        "token_correct",
        "rejected",
        "rejected_request_count",
        "capacity_rejected_events",
        "conflicts",
        "unexplained_loss",
        "admitted_completeness",
    ):
        value = capture.get(key)
        if key == "admitted_completeness":
            field_valid = type(value) in (int, float) and 0 <= value <= 1
        else:
            field_valid = type(value) is int and value >= 0
        capture_counts[key] = value if field_valid else None
    if capture_counts["missing_count"] is None and isinstance(capture.get("missing_ids"), list):
        capture_counts["missing_count"] = len(capture["missing_ids"])
    status = worker.get("status", "not-run")
    return {
        "source": source,
        "status": status if isinstance(status, str) else "not-run",
        "error": worker.get("error"),
        "valid": bool(valid),
        **resources,
        "measurement_window": window,
        "tail": tail,
        "resource_error": resource_error,
        "logical_cpus": worker.get("logical_cpus"),
        "host_memory_mib": total,
        "rss_average_host_pct": (
            average / total_mib * 100
            if average is not None and total_mib is not None and total_mib > 0
            else None
        ),
        "rss_peak_host_pct": (
            peak / total_mib * 100
            if peak is not None and total_mib is not None and total_mib > 0
            else None
        ),
        "load": load_status,
        "capture": capture_status,
        "capture_source": capture.get("capture_source"),
        "capture_completeness": quality["completeness_ratio"],
        "capture_token_accuracy": quality["token_accuracy"],
        "capture_counts": capture_counts,
        "connection_evictions": max(evictions) if evictions else None,
        "probe_drops": probe_drops,
        "probe_drop_phases": probe_drop_phases,
        "ffi_consumer": ffi,
        "ffi_error": ffi_error,
        "ffi_dropped": numeric(final_metrics.get("ffi_dropped", "0")) if ffi is not None else None,
        "safety_stop": safety_stop or None,
    }


def safety_message(record: dict[str, Any]) -> str:
    """Describe each guard with the units used by its command-line threshold."""
    if not isinstance(record, dict):
        return str(record)
    reason = record.get("reason", "unknown")
    dimensions = {
        "available_memory": ("host available RAM", "<", 1024**2, "MiB"),
        "agentsight_rss": ("AgentSight RSS", ">", 1, "MiB"),
        "free_disk": ("free disk", "<", 1024**3, "GiB"),
        "results_budget": ("results size", ">=", 1024**3, "GiB"),
    }
    observed, limit = record.get("observed"), record.get("limit")
    if reason not in dimensions or not all(
        isinstance(value, (int, float)) for value in (observed, limit)
    ):
        return str(reason)
    title, operator, divisor, unit = dimensions[reason]
    return f"{title} {observed / divisor:.2f} {unit} {operator} {limit / divisor:.2f} {unit}"


def reduction(before: float, after: float) -> dict[str, float | None]:
    """Positive reductions indicate less memory; zero baselines have no percentage."""
    return {"mib": before - after, "percent": (before - after) / before * 100 if before else None}


def report(output: Path, sources: dict[str, dict[str, Any]]) -> bool:
    """Print and persist a plain text report with a machine-readable companion."""
    runs = {label: summarize(output / label, source) for label, source in sources.items()}
    error_file = output / "run-error.txt"
    valid = bool(runs) and all(run["valid"] for run in runs.values()) and not error_file.exists()
    comparison: dict[str, Any] = {}
    if valid and len(runs) == 2:
        for key in ("rss_average_mib", "rss_peak_mib"):
            comparison[key] = reduction(runs["before"][key], runs["after"][key])
        for key in ("rss_average_host_pct", "rss_peak_host_pct"):
            before, after = runs["before"][key], runs["after"][key]
            comparison[key] = {
                "percentage_points": (
                    before - after if before is not None and after is not None else None
                )
            }
        for key in ("cpu_average_pct", "cpu_p95_pct", "cpu_peak_pct"):
            before, after = runs["before"][key], runs["after"][key]
            comparison[key] = {
                "percentage_points": before - after,
                "percent": (before - after) / before * 100 if before else None,
            }

    def display(value: float | None, suffix: str = "") -> str:
        return f"{value:.2f}{suffix}" if value is not None else "N/A"

    def drop_count(value: float | None) -> str:
        return f"{value:.0f}" if value is not None else "N/A"

    lines = [
        "AgentSight resource result (process RSS and CPU; MiB = 1,048,576 bytes)",
        "CPU: 100% = one logical CPU; all process threads; values may exceed 100%.",
        "Main statistics cover the load window; response drain is reported separately.",
        "CPU average is time-weighted; CPU P95/peak are interval samples, RSS peak is sampled.",
        "Intervals crossing the load boundary are split proportionally by overlap.",
        (
            f"Resource gate: average CPU {LIMITS['cpu_average_pct'][1]}%, "
            f"average/peak RSS {LIMITS['rss_average_mib'][1]}/"
            f"{LIMITS['rss_peak_mib'][1]} MiB; P95/peak CPU are diagnostic."
        ),
    ]
    settings = read_json(output / "settings.json")
    if settings:
        if settings.get("mode") == "ffi":
            lines.append(
                f"Scope: minimal C FFI host, {settings.get('ffi_api', 'unknown')} callbacks; includes library threads, "
                "conversion, receipt forwarding and the small C host baseline; excludes application callback work."
            )
            lines.append(
                "Capture validation: FFI callback receipts; independent of AgentSight SQLite storage."
            )
        tps = numeric(settings.get("tokens_per_second"))
        duration = numeric(settings.get("duration"))
        if (
            tps is not None
            and duration is not None
            and all(
                settings.get(key) is not None
                for key in ("agents", "tokens_per_response", "payload_kb")
            )
        ):
            lines.append(
                f"Load target: {settings['agents']} agents x {tps:g} output tok/s, "
                f"{duration:g}s; {settings['tokens_per_response']} tokens/response, "
                f"{settings['payload_kb']} KiB request padding"
            )
        if "connection_capacity" in settings:
            lines.append(f"Configured connection capacity: {settings['connection_capacity']}")
        if settings.get("cpu_budget_percent"):
            lines.append(
                f"Configured CPU pacing target: {settings['cpu_budget_percent']}% of one logical CPU (cooperative)"
            )
        if "ring_buffer_mb" in settings:
            lines.append(f"Configured ring buffer: {settings['ring_buffer_mb']} MiB")
    for label, run in runs.items():
        source = run["source"] if isinstance(run.get("source"), dict) else {}
        version = str(source.get("commit", source.get("path", "unknown")))
        if source.get("ref") == "working-tree":
            version += f" + working-tree (tree {source.get('tree', 'unknown')})"
        lines.append(f"{label}: {version}")
    ab = len(runs) == 2
    lines.append(
        f"{'Metric':<24}"
        + "".join(f"{label:>16}" for label in runs)
        + (f"{'Reduction':>28}" if ab else "")
    )
    for title, key, suffix in (
        ("Average RSS", "rss_average_mib", " MiB"),
        ("Peak RSS", "rss_peak_mib", " MiB"),
        ("Average / host RAM", "rss_average_host_pct", "%"),
        ("Peak / host RAM", "rss_peak_host_pct", "%"),
        ("Average CPU", "cpu_average_pct", "%"),
        ("P95 CPU", "cpu_p95_pct", "%"),
        ("Peak CPU", "cpu_peak_pct", "%"),
    ):
        change = comparison.get(key)
        delta = "N/A (invalid)"
        if change is not None:
            if key.endswith("_mib"):
                delta = f"{display(change['mib'])} MiB ({display(change['percent'], '%')})"
            else:
                delta = f"{display(change['percentage_points'])} pp"
                if "percent" in change:
                    delta += f" ({display(change['percent'], '%')})"
        lines.append(
            f"{title:<24}"
            + "".join(f"{display(run[key], suffix):>16}" for run in runs.values())
            + (f"{delta:>28}" if ab else "")
        )
    for title, key in (("Load", "load"), ("Capture", "capture"), ("Run status", "status")):
        lines.append(
            f"{title:<24}"
            + "".join(f"{run[key]:>16}" for run in runs.values())
            + (f"{'-':>28}" if ab else "")
        )
    for label, run in runs.items():
        if run["ffi_consumer"] is not None:
            lines.append(
                f"{label} FFI consumer: {run['ffi_consumer'].get('llm_events', 0)} LLM events (including preflight); dropped={drop_count(run['ffi_dropped'])}"
            )
            if run["ffi_error"]:
                lines.append(f"{label} FFI failed: {run['ffi_error']}")
        lines.append(
            f"{label} CPU measurement: {run['cpu_samples']} samples, "
            f"{display(run['cpu_measurement_seconds'])} s, "
            f"{display(run['cpu_seconds'])} CPU s; logical CPUs: {run['logical_cpus']}"
        )
        if run["resource_error"]:
            lines.append(f"{label} resources: {run['resource_error']}")
        tail = run["tail"]
        if tail is not None:
            lines.append(
                f"{label} response drain: RSS avg/peak "
                f"{display(tail['rss_average_mib'])}/{display(tail['rss_peak_mib'])} MiB; "
                f"CPU avg/P95/peak {display(tail['cpu_average_pct'])}/"
                f"{display(tail['cpu_p95_pct'])}/{display(tail['cpu_peak_pct'])}%"
            )
        if run["safety_stop"]:
            lines.append(f"{label} stopped by resource guard: {safety_message(run['safety_stop'])}")
        drops = run["probe_drops"]
        lines.append(
            f"{label} probe drops (all probe types): "
            f"ring={drop_count(drops['ring_buffer_dropped'])}; "
            f"channel={drop_count(drops['channel_dropped'])}"
        )
        for counter, phases in run["probe_drop_phases"].items():
            lines.append(
                f"{label} {counter} phases: before_load={drop_count(phases['before_load'])}; "
                f"load={drop_count(phases['load'])}; drain={drop_count(phases['tail'])}; "
                f"unattributed={drop_count(phases['unattributed'])}"
            )
        if drops_require_failure(run["probe_drop_phases"]):
            lines.append(
                f"{label} capture failed: probe events were dropped during load/drain or were unattributed"
            )
        elif any(value is not None and value > 0 for value in drops.values()):
            lines.append(
                f"{label} probe drops were confined to pre-load and did not fail the load/drain capture gate"
            )
        if run["capture"] == "FAIL":
            counts = {
                key: str(value) if value is not None else "N/A"
                for key, value in run["capture_counts"].items()
            }
            lines.append(
                f"{label} capture: {counts['complete']}/{counts['sent']} complete; "
                f"{counts['missing_count']} missing; "
                f"{counts['token_correct']}/{counts['sent']} token-correct"
            )
            if run["connection_evictions"] is not None:
                lines.append(f"{label} connection evictions: {run['connection_evictions']:.0f}")
    lines.append(f"Result: {'VALID' if valid else 'INVALID; do not infer a resource improvement'}")
    if error_file.exists():
        lines.append(f"Error: {error_file.read_text(errors='replace').strip()}")
    for label, run in runs.items():
        if run["error"]:
            lines.append(f"{label} error: {run['error']}")
            if isinstance(run["error"], str):
                for name in ("trace.log", "runner.log", "worker.log"):
                    log = output / label / name
                    if name in run["error"] and log.exists():
                        lines.extend(log.read_text(errors="replace").splitlines()[-4:])
    lines.append(f"Artifacts: {output}")
    text = "\n".join(lines) + "\n"
    (output / "resource-report.txt").write_text(text)
    (output / "resource-summary.json").write_text(
        json.dumps(
            {
                "valid": valid,
                "runs": runs,
                "comparison": comparison,
                "rss_unit": "MiB",
                "cpu_unit": "% of one logical CPU (100% = one logical CPU)",
                "cpu_average_method": "time-weighted by interval overlap with the load window",
                "comparison_order": list(runs),
                "settings": settings,
            },
            indent=2,
        )
        + "\n"
    )
    print(text, end="", flush=True)
    return valid
