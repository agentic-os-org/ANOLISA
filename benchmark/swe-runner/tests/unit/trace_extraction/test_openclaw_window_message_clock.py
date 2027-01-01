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

"""Window selection must honor wrapped OpenClaw message timestamps."""

import json
from pathlib import Path

from swe_runner.trace_extraction.openclaw_jsonl import (
    iter_openclaw_jsonl_traces,
    reconstruct_openclaw_jsonl_session,
)

INSTANT = 1_700_000_000_000_000_000
MILLIS = 1_700_000_000_000
ISO = "2023-11-14T22:13:20+00:00"


def _root(tmp_path):
    root = tmp_path / "profile" / "agents" / "case" / "sessions"
    root.mkdir(parents=True)
    return root


def _write(root, name, message, **envelope):
    event = {"type": "message", "message": message, **envelope}
    (root / f"{name}.jsonl").write_text(json.dumps(event), encoding="utf-8")


def _assistant(timestamp=MILLIS, **extra):
    return {"role": "assistant", "timestamp": timestamp,
            "usage": {"input": 10, "output": 2}, **extra}


def _run_offsets(tmp_path, *, envelope=None, base=MILLIS):
    root = _root(tmp_path)
    for offset in (-1, 0, 1):
        _write(root, f"run{offset}", _assistant(base + offset), **(envelope or {}))
    return root


def _select(tmp_path, start=INSTANT, end=INSTANT, **kwargs):
    return iter_openclaw_jsonl_traces(
        profiles_root=tmp_path, start_ns=start, end_ns=end, **kwargs)


def test_message_clock_selects_only_in_window_session(tmp_path):
    _run_offsets(tmp_path)
    traces = _select(tmp_path)
    assert [trace["session_id"] for trace in traces] == ["run0"]


def test_message_clock_sets_step_timestamp(tmp_path):
    _run_offsets(tmp_path)
    trace = _select(tmp_path)[0]
    assert trace["steps"][0]["timestamp_ns"] == INSTANT


def test_message_clock_sets_event_bounds(tmp_path):
    _run_offsets(tmp_path)
    trace = _select(tmp_path)[0]
    assert trace["first_event_at"] == trace["last_event_at"] == ISO


def test_message_clock_counts_only_selected_input_tokens(tmp_path):
    _run_offsets(tmp_path)
    traces = _select(tmp_path)
    assert sum(trace["total_input_tokens"] for trace in traces) == 10


def test_message_clock_counts_only_selected_output_tokens(tmp_path):
    _run_offsets(tmp_path)
    traces = _select(tmp_path)
    assert sum(trace["total_output_tokens"] for trace in traces) == 2


def test_earlier_message_clock_session_is_excluded(tmp_path):
    _run_offsets(tmp_path)
    traces = _select(tmp_path)
    assert "run-1" not in [trace["session_id"] for trace in traces]


def test_later_message_clock_session_is_excluded(tmp_path):
    _run_offsets(tmp_path)
    traces = _select(tmp_path)
    assert "run1" not in [trace["session_id"] for trace in traces]


def test_window_includes_message_clock_at_lower_bound(tmp_path):
    _run_offsets(tmp_path)
    traces = _select(tmp_path, INSTANT, INSTANT + 1)
    assert [trace["session_id"] for trace in traces] == ["run0"]


def test_window_includes_message_clock_at_upper_bound(tmp_path):
    _run_offsets(tmp_path)
    traces = _select(tmp_path, INSTANT - 1, INSTANT)
    assert [trace["session_id"] for trace in traces] == ["run0"]


def test_window_before_message_clock_selects_none(tmp_path):
    _run_offsets(tmp_path)
    assert _select(tmp_path, INSTANT - 5_000_000, INSTANT - 2_000_000) == []


def test_window_after_message_clock_selects_none(tmp_path):
    _run_offsets(tmp_path)
    assert _select(tmp_path, INSTANT + 2_000_000, INSTANT + 5_000_000) == []


def test_window_selects_earlier_message_clock(tmp_path):
    _run_offsets(tmp_path)
    instant = INSTANT - 1_000_000
    traces = _select(tmp_path, instant, instant)
    assert [trace["session_id"] for trace in traces] == ["run-1"]


def test_window_selects_later_message_clock(tmp_path):
    _run_offsets(tmp_path)
    instant = INSTANT + 1_000_000
    traces = _select(tmp_path, instant, instant)
    assert [trace["session_id"] for trace in traces] == ["run1"]


def test_summary_only_window_uses_message_clock(tmp_path):
    _run_offsets(tmp_path)
    traces = _select(tmp_path, summary_only=True)
    assert [trace["session_id"] for trace in traces] == ["run0"]
    assert traces[0]["total_input_tokens"] == 10


def test_explicit_selection_survives_window_filter(tmp_path):
    _run_offsets(tmp_path)
    selected = _select(tmp_path, session_ids={"run-1"})
    assert [trace["session_id"] for trace in selected] == ["run-1"]
    assert [trace["session_id"] for trace in _select(tmp_path)] == ["run0"]


def test_undated_session_remains_in_window(tmp_path):
    root = _root(tmp_path)
    _write(root, "undated", {"role": "assistant", "usage": {"input": 10, "output": 2}})
    _write(root, "dated", _assistant())
    traces = _select(tmp_path)
    assert {trace["session_id"] for trace in traces} == {"dated", "undated"}
    dated = next(trace for trace in traces if trace["session_id"] == "dated")
    assert dated["steps"][0]["timestamp_ns"] == INSTANT


def test_invalid_envelope_timestamp_uses_message_clock(tmp_path):
    _run_offsets(tmp_path, envelope={"timestamp": "invalid"})
    traces = _select(tmp_path)
    assert [trace["session_id"] for trace in traces] == ["run0"]


def test_reconstruction_window_uses_message_clock(tmp_path):
    root = _run_offsets(tmp_path)
    inside = reconstruct_openclaw_jsonl_session(root / "run0.jsonl", window=(INSTANT, INSTANT))
    outside = reconstruct_openclaw_jsonl_session(root / "run-1.jsonl", window=(INSTANT, INSTANT))
    assert inside is not None and inside["steps"][0]["timestamp_ns"] == INSTANT
    assert outside is None
