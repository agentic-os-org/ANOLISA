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

"""Malformed entry timestamps must not discard usable OpenClaw transcripts."""

import json
from pathlib import Path

import pytest

from swe_runner.trace_extraction.helpers import ExtractionError, parse_time_value
from swe_runner.trace_extraction.openclaw_jsonl import (
    _timestamp_ns,
    iter_openclaw_jsonl_traces,
    reconstruct_openclaw_jsonl_session,
)


@pytest.mark.parametrize("field", ["timestamp", "created_at", "createdAt", "time"])
def test_invalid_timestamp_fields_warn_and_return_unknown(field: str, caplog: pytest.LogCaptureFixture) -> None:
    assert _timestamp_ns({field: "not a timestamp"}) is None
    assert field in caplog.text
    assert "not a timestamp" in caplog.text


def test_invalid_primary_timestamp_uses_valid_fallback() -> None:
    assert _timestamp_ns({"timestamp": "invalid", "created_at": "2026-04-24T00:00:01Z"}) == parse_time_value(
        "2026-04-24T00:00:01Z"
    )


@pytest.mark.parametrize(
    ("field", "invalid"),
    [
        ("timestamp_ns", False),
        ("timestampNs", True),
        ("created_at_ns", -(10**24)),
        ("createdAtNs", 10**24),
        ("timestamp", "9999-12-31T23:59:59.999999999Z"),
        ("time", "²"),
    ],
)
def test_bad_clock_does_not_lose_a_turn(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, field: str, invalid: object
) -> None:
    sessions = tmp_path / "profile" / "agents" / "case" / "sessions"
    sessions.mkdir(parents=True)
    event = {"role": "assistant", "usage": {"input": 7}, field: invalid}
    if field != "time":
        event["time"] = "2026-04-24T00:00:01Z"
    (sessions / "session.jsonl").write_text(json.dumps(event), encoding="utf-8")

    instant = parse_time_value("2026-04-24T00:00:01Z")
    traces = iter_openclaw_jsonl_traces(profiles_root=tmp_path, start_ns=instant, end_ns=instant)

    assert field in caplog.text
    assert len(traces) == 1
    assert traces[0]["total_input_tokens"] == 7
    assert traces[0]["steps"][0]["timestamp_ns"] == (None if field == "time" else instant)


def _write_session(path: Path, *, malformed: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    entries = [
        {"type": "session", "id": path.stem, "timestamp": "invalid" if malformed else "2026-04-24T00:00:00Z"},
        {"role": "user", "content": "Issue ID: django__django-1234", "timestamp": "2026-04-24T00:00:01Z"},
        {
            "role": "assistant",
            "timestamp": "invalid" if malformed else "2026-04-24T00:00:02Z",
            "content": "I will inspect the repository.",
            "usage": {"input": 25, "output": 5},
        },
        {
            "role": "assistant",
            "timestamp": "2026-04-24T00:00:03Z",
            "content": "The change is complete.",
            "usage": {"input": 30, "output": 8},
        },
    ]
    path.write_text("\n".join(json.dumps(entry) for entry in entries) + "\n", encoding="utf-8")


def test_reconstruction_preserves_messages_and_usage(tmp_path: Path) -> None:
    path = tmp_path / "session.jsonl"
    _write_session(path, malformed=True)

    trace = reconstruct_openclaw_jsonl_session(path)

    assert trace is not None
    assert trace["total_input_tokens"] == 55
    assert trace["total_output_tokens"] == 13
    assert trace["first_event_at"] == "2026-04-24T00:00:01+00:00"
    assert trace["last_event_at"] == "2026-04-24T00:00:03+00:00"
    assert trace["steps"][0]["timestamp_ns"] is None
    assert "timestamp" not in trace["steps"][0]
    assert trace["steps"][0]["assistant_output"] == [{"type": "text", "content": "I will inspect the repository."}]


@pytest.mark.parametrize("envelope", [{}, {"timestamp": "invalid"}, {"timestampNs": 10**24}])
def test_message_clock_filters_wrapped_sessions(tmp_path: Path, envelope: dict[str, object]) -> None:
    sessions = tmp_path / "profile" / "agents" / "case" / "sessions"
    sessions.mkdir(parents=True)
    for delta in (-1, 0, 1):
        message = {
            "role": "assistant",
            "timestamp": 1_700_000_000_000 + delta,
            "usage": {"input": 10, "output": 2},
        }
        event = {"type": "message", "message": message, **envelope}
        (sessions / f"run{delta}.jsonl").write_text(json.dumps(event), encoding="utf-8")

    instant = 1_700_000_000_000_000_000
    traces = iter_openclaw_jsonl_traces(profiles_root=tmp_path, start_ns=instant, end_ns=instant)
    assert [trace["session_id"] for trace in traces] == ["run0"]
    assert traces[0]["steps"][0]["timestamp_ns"] == instant
    assert traces[0]["first_event_at"] == traces[0]["last_event_at"] == "2023-11-14T22:13:20+00:00"
    assert (traces[0]["total_input_tokens"], traces[0]["total_output_tokens"]) == (10, 2)

    selected = iter_openclaw_jsonl_traces(
        profiles_root=tmp_path, start_ns=instant, end_ns=instant, session_ids={"run-1"}
    )
    assert [trace["session_id"] for trace in selected] == ["run-1"]
    assert selected[0]["steps"][0]["timestamp_ns"] == instant - 1_000_000


def test_envelope_fields_precede_message_clock() -> None:
    message = {"timestamp": 1_700_000_000_000}
    assert _timestamp_ns({"message": message, "time": "2026-01-01T00:00:00Z"}) == 1_767_225_600_000_000_000
    assert _timestamp_ns({"message": message, "timestamp_ns": 0}) == 0


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, 0),
        (123, 123_000_000),
        ("1700000000000", 1_700_000_000_000_000_000),
        ("2024-01-01T00:00:00.123456789Z", 1_704_067_200_123_456_789),
    ],
)
def test_native_message_clocks_keep_units_and_precision(value: int | str, expected: int) -> None:
    assert _timestamp_ns({"message": {"timestamp": value}}) == expected


@pytest.mark.parametrize("value", [None, True, -1, 10**25, "invalid", " now "])
def test_bad_message_clock_remains_undated(value: object) -> None:
    assert _timestamp_ns({"message": {"timestamp": value}}) is None


def test_window_collection_preserves_other_sessions(tmp_path: Path) -> None:
    sessions = tmp_path / "profile" / "agents" / "agent" / "sessions"
    _write_session(sessions / "a-malformed.jsonl", malformed=True)
    _write_session(sessions / "b-valid.jsonl", malformed=False)

    traces = iter_openclaw_jsonl_traces(
        profiles_root=tmp_path,
        start_ns=parse_time_value("2026-04-24T00:00:00Z"),
        end_ns=parse_time_value("2026-04-24T00:00:10Z"),
    )

    assert {trace["session_id"] for trace in traces} == {"a-malformed", "b-valid"}
    assert all(trace["total_input_tokens"] == 55 for trace in traces)


def test_explicit_timestamp_validation_remains_strict() -> None:
    with pytest.raises(ExtractionError, match="Invalid timestamp"):
        parse_time_value("invalid")


def test_session_header_bounds_undated_steps(tmp_path: Path) -> None:
    sessions = tmp_path / "profile" / "agents" / "case" / "sessions"
    sessions.mkdir(parents=True)
    instant = 1_700_000_000_000_000_000
    for name, offset in (("old", -1), ("current", 0), ("later", 1)):
        entries = [
            {"type": "session", "id": name, "timestamp_ns": instant + offset},
            {"role": "assistant", "usage": {"input": 25, "output": 5}},
        ]
        (sessions / f"{name}.jsonl").write_text("\n".join(map(json.dumps, entries)), encoding="utf-8")

    traces = iter_openclaw_jsonl_traces(profiles_root=tmp_path, start_ns=instant, end_ns=instant)
    assert [trace["session_id"] for trace in traces] == ["current"]
    assert traces[0]["total_input_tokens"] == 25
    assert traces[0]["steps"][0]["timestamp_ns"] is None

    explicit = iter_openclaw_jsonl_traces(profiles_root=tmp_path, start_ns=instant, end_ns=instant, session_ids={"old"})
    assert [trace["session_id"] for trace in explicit] == ["old"]


@pytest.mark.parametrize(
    ("header_time", "step_time", "expected"),
    [(0, 42, True), (42, 0, False), (0, None, False), (None, None, True)],
)
def test_step_time_precedes_session_clock(
    tmp_path: Path, header_time: int | None, step_time: int | None, expected: bool
) -> None:
    path = tmp_path / "profile" / "agents" / "case" / "sessions" / "run.jsonl"
    path.parent.mkdir(parents=True)
    entries = [
        {"type": "session", "id": "run", "timestamp_ns": header_time},
        {"role": "assistant", "usage": {"input": 7}, "timestamp_ns": step_time},
    ]
    path.write_text("\n".join(map(json.dumps, entries)), encoding="utf-8")
    traces = iter_openclaw_jsonl_traces(profiles_root=tmp_path, start_ns=42, end_ns=42)
    assert bool(traces) is expected


@pytest.mark.parametrize(("later_id", "included"), [("run", False), ("other", True)])
def test_only_matching_headers_can_date_undated_steps(tmp_path: Path, later_id: str, included: bool) -> None:
    path = tmp_path / "profile" / "agents" / "case" / "sessions" / "run.jsonl"
    path.parent.mkdir(parents=True)
    entries = [
        {"type": "session", "id": "run"},
        {"role": "assistant", "usage": {"input": 7}},
        {"type": "session", "id": later_id, "timestamp_ns": 1},
    ]
    path.write_text("\n".join(map(json.dumps, entries)), encoding="utf-8")
    traces = iter_openclaw_jsonl_traces(profiles_root=tmp_path, start_ns=2, end_ns=3)
    assert bool(traces) is included
