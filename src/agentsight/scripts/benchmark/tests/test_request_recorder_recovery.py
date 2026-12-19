"""Regression tests for RequestRecorder ledger switch error recovery."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

SINGLE_RUN = Path(__file__).parents[1] / "single_run"
sys.path.insert(0, str(SINGLE_RUN))


def test_request_recorder_reopens_previous_run_after_failed_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mock_llm_server import RequestRecorder

    recorder = RequestRecorder(tmp_path)
    orig_open = Path.open
    fail_once = {"armed": True}

    def flaky_open(self: Path, *args, **kwargs):
        if self.name == "run-b.jsonl" and fail_once["armed"]:
            fail_once["armed"] = False
            raise OSError("disk full")
        return orig_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", flaky_open)
    try:
        recorder.record("run-a", "req-1", 200)
        with pytest.raises(OSError, match="disk full"):
            recorder.record("run-b", "req-2", 200)
        recorder.record("run-a", "req-3", 200)
    finally:
        recorder.close()

    lines = [
        json.loads(line)
        for line in (tmp_path / "run-a.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert [row["request_id"] for row in lines] == ["req-1", "req-3"]


@pytest.mark.parametrize("switch_runs", [True, False])
def test_request_recorder_reopens_run_after_close_flush_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, switch_runs: bool,
) -> None:
    from mock_llm_server import RequestRecorder

    recorder = RequestRecorder(tmp_path)
    flush_error = OSError("ledger flush failed")

    def fail_flush() -> None:
        raise flush_error

    try:
        recorder.record("run-a", "req-1", 200)
        handle = recorder.handle
        assert handle is not None
        monkeypatch.setattr(handle, "flush", fail_flush)
        with pytest.raises(OSError) as raised:
            if switch_runs:
                recorder.record("run-b", "req-2", 200)
            else:
                recorder.close()
        assert raised.value is flush_error
        assert handle.closed
        assert not (tmp_path / "run-b.jsonl").exists()
        recorder.record("run-a", "req-3", 200)
    finally:
        recorder.close()

    lines = (tmp_path / "run-a.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["request_id"] for line in lines] == ["req-1", "req-3"]
