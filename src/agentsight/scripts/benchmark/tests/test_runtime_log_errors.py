from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[5]
BENCH = ROOT / "src/agentsight/scripts/benchmark"
sys.path.insert(0, str(BENCH / "single_run"))
sys.path.insert(0, str(BENCH / "campaign"))

import campaign_runtime as runtime


@pytest.mark.parametrize(
    "message",
    [
        "Failed to store completed local call: database or disk is full",
        "Completed local call cannot be retried in SQLite (response_id=r1): disk",
        "SQLite retry wait stopped or timed out; dropping in-flight capture with 4 events",
        "Failed to persist in-flight capture: disk full",
        "Failed to insert drained pending call abc",
        "Failed to complete drained pending call: abc",
        "[DrainCheck] FAIL enrich SSE: timeout",
    ],
)
def test_local_sqlite_capture_drops_are_database_write(message):
    assert runtime.runtime_log_errors(message + "\n") == ["database_write"]


@pytest.mark.parametrize(
    "line",
    [
        "INFO OOM recovery: no OOM kill events found in dmesg",
        "INFO OOM recovery: scanning /sys/fs/cgroup/memory.events",
    ],
)
def test_benign_oom_recovery_startup_log_is_clean(line):
    assert runtime.runtime_log_errors(line + "\n") == []


def test_real_oom_kill_is_still_reported():
    assert runtime.runtime_log_errors("kernel: Out of memory: Killed process 42\n") == ["oom"]


def test_capture_treats_oom_recovery_info_as_clean_interval(tmp_path):
    source, destination = tmp_path / "source.log", tmp_path / "capture.log"
    source.write_bytes(b"OOM recovery: no OOM kill events found in dmesg\n")

    assert runtime.capture_runtime_log(source, 0, destination) == (True, [])
    assert destination.read_bytes() == b"OOM recovery: no OOM kill events found in dmesg\n"
