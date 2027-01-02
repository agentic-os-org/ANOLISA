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

"""Envelope clock precedence and native Pi message timestamp parsing."""

import json

from swe_runner.trace_extraction.openclaw_jsonl import (
    _timestamp_ns,
    iter_openclaw_jsonl_traces,
)

INSTANT = 1_700_000_000_000_000_000
MILLIS = 1_700_000_000_000
ISO = "2023-11-14T22:13:20+00:00"


def _root(tmp_path):
    root = tmp_path / "profile" / "agents" / "case" / "sessions"
    root.mkdir(parents=True)
    return root


def _write(root, name, timestamp):
    event = {"type": "message", "message": {
        "role": "assistant", "timestamp": timestamp,
        "usage": {"input": 10, "output": 2}}}
    (root / f"{name}.jsonl").write_text(json.dumps(event), encoding="utf-8")


def test_envelope_timestamp_precedes_message_clock():
    entry = {"timestamp": ISO, "message": {"timestamp": 123}}
    assert _timestamp_ns(entry) == INSTANT
    assert _timestamp_ns({"message": {"timestamp": 123}}) == 123_000_000


def test_envelope_nanoseconds_zero_precedes_message_clock():
    entry = {"timestamp_ns": 0, "message": {"timestamp": MILLIS}}
    assert _timestamp_ns(entry) == 0
    assert _timestamp_ns({"message": {"timestamp": 123}}) == 123_000_000


def test_created_at_precedes_message_clock():
    entry = {"created_at": ISO, "message": {"timestamp": 123}}
    assert _timestamp_ns(entry) == INSTANT
    assert _timestamp_ns({"message": {"timestamp": 123}}) == 123_000_000


def test_time_precedes_message_clock():
    entry = {"time": ISO, "message": {"timestamp": 123}}
    assert _timestamp_ns(entry) == INSTANT
    assert _timestamp_ns({"message": {"timestamp": 123}}) == 123_000_000


def test_invalid_envelope_falls_back_to_message_clock():
    entry = {"timestamp": "invalid", "message": {"timestamp": MILLIS}}
    assert _timestamp_ns(entry) == INSTANT


def test_message_clock_small_integer_is_milliseconds():
    assert _timestamp_ns({"message": {"timestamp": 123}}) == 123_000_000


def test_message_clock_numeric_string_is_milliseconds():
    assert _timestamp_ns({"message": {"timestamp": "123"}}) == 123_000_000
    assert _timestamp_ns({"message": {"timestamp": str(MILLIS)}}) == INSTANT


def test_message_clock_iso_string_keeps_utc_instant():
    entry = {"message": {"timestamp": "2024-01-01T00:00:00Z"}}
    assert _timestamp_ns(entry) == 1_704_067_200_000_000_000


def test_message_clock_iso_fraction_keeps_nanoseconds():
    entry = {"message": {"timestamp": "2024-01-01T00:00:00.123456789Z"}}
    assert _timestamp_ns(entry) == 1_704_067_200_123_456_789


def test_message_clock_float_is_milliseconds():
    entry = {"message": {"timestamp": MILLIS + 0.5}}
    assert _timestamp_ns(entry) == INSTANT + 500_000


def test_negative_and_missing_message_clocks_stay_undated():
    assert _timestamp_ns({"message": {"timestamp": -1}}) is None
    assert _timestamp_ns({"message": {"timestamp": None}}) is None
    assert _timestamp_ns({"message": {"timestamp": 123}}) == 123_000_000


def test_boolean_message_clock_warns_and_stays_undated(caplog):
    assert _timestamp_ns({"message": {"timestamp": True}}) is None
    assert "message.timestamp" in caplog.text
    assert _timestamp_ns({"message": {"timestamp": 123}}) == 123_000_000


def test_malformed_message_clock_string_warns(caplog):
    assert _timestamp_ns({"message": {"timestamp": "not-a-time"}}) is None
    assert "message.timestamp" in caplog.text
    assert _timestamp_ns({"message": {"timestamp": 123}}) == 123_000_000


def test_overflowing_message_clock_stays_undated():
    assert _timestamp_ns({"message": {"timestamp": 10**25}}) is None
    assert _timestamp_ns({"message": {"timestamp": 123}}) == 123_000_000


def test_explicit_selection_keeps_message_clock_step(tmp_path):
    root = _root(tmp_path)
    _write(root, "run-1", MILLIS - 1)
    selected = iter_openclaw_jsonl_traces(
        profiles_root=tmp_path, start_ns=INSTANT, end_ns=INSTANT, session_ids={"run-1"})
    assert [trace["session_id"] for trace in selected] == ["run-1"]
    assert selected[0]["steps"][0]["timestamp_ns"] == INSTANT - 1_000_000


def test_undated_session_keeps_null_step_timestamp(tmp_path):
    root = _root(tmp_path)
    (root / "undated.jsonl").write_text(json.dumps({"type": "message", "message": {
        "role": "assistant", "usage": {"input": 1}}}), encoding="utf-8")
    _write(root, "dated", MILLIS)
    traces = iter_openclaw_jsonl_traces(profiles_root=tmp_path, start_ns=INSTANT, end_ns=INSTANT)
    by_id = {trace["session_id"]: trace for trace in traces}
    assert by_id["undated"]["steps"][0]["timestamp_ns"] is None
    assert by_id["dated"]["steps"][0]["timestamp_ns"] == INSTANT


def test_message_clock_direct_returns_nanoseconds():
    assert _timestamp_ns({"message": {"timestamp": MILLIS}}) == INSTANT


def test_valid_envelope_skips_malformed_message_clock(caplog):
    entry = {"timestamp": ISO, "message": {"timestamp": "bad"}}
    assert _timestamp_ns(entry) == INSTANT
    assert "message.timestamp" not in caplog.text
    assert _timestamp_ns({"message": {"timestamp": 123}}) == 123_000_000
