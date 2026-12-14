"""Regression tests for AgentSight campaign runtime-log verdict classification."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

BENCHMARK_DIR = Path(__file__).parents[1]
sys.path.insert(0, str(BENCHMARK_DIR / "campaign"))
sys.path.insert(0, str(BENCHMARK_DIR / "single_run"))

import campaign
import campaign_runtime


def _clean_summary() -> dict[str, object]:
    return {
        "input_qps": 2.0,
        "effective_qps": 2.0,
        "http_success_rate": 1.0,
        "http_error_rate": 0.0,
        "timeout_rate": 0.0,
        "trace_completeness": 1.0,
        "token_accuracy": 1.0,
        "drop_rate": 0.0,
        "latency_ms": {"p99": 10.0},
        "resources": {
            "rss_mb": {"avg": 100.0, "max": 110.0},
            "channel_length": {"avg": 2.0, "max": 3.0},
            "connection_cache_bytes": {"avg": 20.0, "max": 30.0},
            "event_channel_bytes": {"avg": 40.0, "max": 50.0},
            "pending_genai_bytes": {"avg": 60.0, "max": 70.0},
        },
        "process_survived": True,
        "runtime_clean": True,
    }


def _thresholds() -> dict[str, float]:
    return {
        "min_throughput_ratio": 0.9,
        "min_http_success_rate": 0.99,
        "min_trace_completeness": 0.999,
        "min_token_accuracy": 1.0,
        "max_p99_ms": 100.0,
        "max_drop_rate": 0.01,
        "max_rss_mb": 200.0,
    }


@pytest.mark.parametrize(
    "message",
    [
        "Failed to store completed local call: database or disk is full",
        "Completed local call cannot be retried in SQLite (response_id=resp-1): disk I/O error",
        "SQLite retry wait stopped or timed out; dropping in-flight capture with 3 events",
        "Failed to persist in-flight capture: database is locked",
        "Failed to insert drained pending call call-7: disk I/O error",
        "Failed to complete drained pending call: database is locked",
        "[DrainCheck] FAIL enrich SSE: database is locked",
    ],
)
def test_local_sqlite_and_drain_failures_fail_runtime_clean(
    tmp_path: Path, message: str
) -> None:
    source = tmp_path / "agentsight.log"
    destination = tmp_path / "captured.log"
    source.write_text(message + "\n", encoding="utf-8")

    clean, errors = campaign_runtime.capture_runtime_log(source, 0, destination)
    assert clean is False
    assert errors == ["database_write"]

    measured = _clean_summary()
    measured["runtime_clean"] = clean
    evaluation = campaign.evaluate(measured, _thresholds())
    assert evaluation["verdict"] == "FAIL"
    assert evaluation["failed"] == ["runtime_clean"]


@pytest.mark.parametrize(
    "message",
    [
        "2026-12-14T00:00:00Z INFO OOM recovery: no OOM kill events found in dmesg",
        "2026-12-14T00:00:00Z INFO OOM recovery: scanning dmesg, since_ns=0",
        "SQLite retry queue full; waiting with the current capture in flight",
    ],
)
def test_benign_startup_and_backpressure_logs_do_not_fail_runtime_clean(
    tmp_path: Path, message: str
) -> None:
    source = tmp_path / "agentsight.log"
    destination = tmp_path / "captured.log"
    source.write_text(message + "\n", encoding="utf-8")

    assert campaign_runtime.capture_runtime_log(source, 0, destination) == (True, [])
    assert campaign_runtime.RUNTIME_ERROR_PATTERNS["oom"].search(message) is None


def test_rotated_log_with_benign_oom_recovery_stays_inconclusive(
    tmp_path: Path,
) -> None:
    source = tmp_path / "agentsight.log"
    destination = tmp_path / "captured.log"
    source.write_text("before rotation\n" * 8, encoding="utf-8")
    start = campaign_runtime.log_position(source)
    assert start is not None

    # Replace log with a restarted tracer emitting only the healthy OOM recovery message.
    rotated = tmp_path / "agentsight.log.new"
    rotated.write_text(
        "INFO OOM recovery: scanning dmesg, since_ns=0\n"
        "INFO OOM recovery: no OOM kill events found in dmesg\n",
        encoding="utf-8",
    )
    rotated.replace(source)

    clean, errors = campaign_runtime.capture_runtime_log(source, start, destination)
    assert clean is None
    assert errors == []


@pytest.mark.parametrize(
    "real_oom_line",
    [
        "[DrainCheck] PID 1234 was OOM-killed while serving requests",
        "kernel: Out of memory: Killed process 1234 (agentsight)",
        "WARN OOM recovery: found 2 OOM kill events in dmesg",
    ],
)
def test_benign_oom_recovery_line_does_not_mask_real_oom_kill(
    tmp_path: Path, real_oom_line: str
) -> None:
    source = tmp_path / "agentsight.log"
    destination = tmp_path / "captured.log"
    source.write_text(
        "INFO OOM recovery: no OOM kill events found in dmesg\n"
        + real_oom_line
        + "\n",
        encoding="utf-8",
    )

    clean, errors = campaign_runtime.capture_runtime_log(source, 0, destination)
    assert clean is False
    assert errors == ["oom"]
