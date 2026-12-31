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

"""Regression tests for SWE-runner trace planning, recording, and SQLite accounting."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from swe_runner.trace_extraction import openclaw_sqlite, recording
from swe_runner.trace_extraction.helpers import ExtractionError
from swe_runner.trace_extraction.openclaw_sqlite import SqliteUsageError
from swe_runner.trace_extraction.plan import TraceCollectionPlan


def _create_store(
    store_path: Path,
    rows: list[tuple[object, int, dict[str, object]]],
    aggregate: dict[str, object] | None = None,
) -> Path:
    store_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(store_path)
    with conn:
        conn.execute(
            "CREATE TABLE transcript_events (session_id TEXT, seq INTEGER, event_json TEXT, created_at TEXT)"
        )
        conn.execute("CREATE TABLE trajectory_runtime_events (event_json TEXT)")
        for session_id, seq, event in rows:
            conn.execute(
                "INSERT INTO transcript_events VALUES (?, ?, ?, ?)",
                (session_id, seq, json.dumps(event), "2026-12-21T00:00:00Z"),
            )
        if aggregate is not None:
            conn.execute(
                "INSERT INTO trajectory_runtime_events VALUES (?)",
                (json.dumps({"type": "model.completed", "data": {"usage": aggregate}}),),
            )
    conn.close()
    return store_path


def test_load_metadata_accepts_utf8_bom(tmp_path: Path) -> None:
    metadata = tmp_path / "run_metadata.json"
    payload = {
        "started_at_ns": 1000,
        "ended_at_ns": 2000,
        "session_ids": {"inst-1": "sess-1"},
    }
    metadata.write_bytes(b"\xef\xbb\xbf" + json.dumps(payload).encode("utf-8"))

    resolved = TraceCollectionPlan.resolve(run_metadata_path=metadata)
    assert resolved.should_collect is True
    assert resolved.start_ns == 1000
    assert resolved.end_ns == 2000 + 10_000_000_000


@pytest.mark.parametrize("field", ["started_at_ns", "ended_at_ns"])
@pytest.mark.parametrize("bad_value", ["not-an-int", 12.5, -1, ["100"], {"ns": 1}])
def test_metadata_rejects_non_integer_and_negative_timestamps(
    tmp_path: Path, field: str, bad_value: object
) -> None:
    metadata = tmp_path / "run_metadata.json"
    payload: dict[str, object] = {
        "started_at_ns": 1_000_000_000,
        "ended_at_ns": 2_000_000_000,
        "session_ids": {"inst-1": "sess-1"},
    }
    payload[field] = bad_value
    metadata.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(
        ExtractionError, match=rf"{field} must be an integer nanosecond timestamp"
    ):
        TraceCollectionPlan.resolve(run_metadata_path=metadata)


def test_resolve_rejects_reversed_metadata_window_before_grace_padding(
    tmp_path: Path,
) -> None:
    metadata = tmp_path / "run_metadata.json"
    metadata.write_text(
        json.dumps(
            {
                "started_at_ns": 20_000_000_000,
                "ended_at_ns": 15_000_000_000,
                "session_ids": {"inst-1": "sess-1"},
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(
        ExtractionError, match="end must be greater than or equal to start"
    ):
        TraceCollectionPlan.resolve(run_metadata_path=metadata)


def test_write_trace_file_rejects_nan_and_fsyncs_before_publish(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match="Out of range float values"):
        recording._write_trace_file("inst-1", tmp_path, {"score": float("nan")})
    assert not list(tmp_path.rglob("trace*.json"))

    fsync_calls: list[int] = []
    real_fsync = os.fsync

    def track_fsync(fd: int) -> None:
        fsync_calls.append(fd)
        real_fsync(fd)

    with patch("swe_runner.trace_extraction.recording.os.fsync", side_effect=track_fsync):
        path = recording._write_trace_file(
            "inst-1", tmp_path, {"issue_id": "inst-1", "score": 1.0}
        )
    assert path.is_file()
    assert len(fsync_calls) == 1
    assert json.loads(path.read_text(encoding="utf-8"))["score"] == 1.0


@pytest.mark.parametrize("bad_binding", ["", "   ", None, 123])
def test_record_window_ignores_empty_or_nonstring_session_binding(
    tmp_path: Path, bad_binding: object
) -> None:
    sample_trace = {
        "session_id": "s1",
        "issue_id": "valid-instance",
        "messages": [],
    }
    recorder = recording.OpenClawJsonlTraceRecorder(profiles_root=tmp_path)
    with patch(
        "swe_runner.trace_extraction.recording.iter_openclaw_jsonl_traces",
        return_value=[sample_trace],
    ):
        files = recorder.record_window(
            start_ns=1,
            end_ns=2,
            trace_root=tmp_path / "traces",
            session_instances={"s1": bad_binding},  # type: ignore[dict-item]
        )

    assert len(files) == 1
    assert json.loads(files[0].read_text(encoding="utf-8"))["issue_id"] == "valid-instance"


def test_sqlite_as_int_clamps_negative_optional_counters(tmp_path: Path) -> None:
    assert openclaw_sqlite._as_int(-99) == 0
    assert openclaw_sqlite._as_int(True) == 0
    assert openclaw_sqlite._as_int(7) == 7

    store = _create_store(
        tmp_path / "openclaw-agent.sqlite",
        rows=[
            (
                "s1",
                1,
                {
                    "message": {
                        "role": "assistant",
                        "usage": {
                            "input": 10,
                            "output": 2,
                            "cacheRead": 3,
                            "cacheWrite": -99,
                        },
                    }
                },
            )
        ],
        aggregate={"input": 10, "output": 2, "cacheRead": 3, "total": -5},
    )
    usage = openclaw_sqlite.read_store_usage(store)
    assert usage.cache_write_tokens == 0
    assert usage.reported is not None
    assert usage.reported["total"] == 0


def test_sqlite_skips_roleless_messages_from_billed_turns(tmp_path: Path) -> None:
    store = _create_store(
        tmp_path / "openclaw-agent.sqlite",
        rows=[
            (
                "s1",
                1,
                {
                    "message": {
                        "role": "assistant",
                        "usage": {"input": 10, "output": 2, "cacheRead": 3},
                    }
                },
            ),
            (
                "s1",
                2,
                {
                    "message": {
                        "usage": {"input": 50, "output": 5, "cacheRead": 5},
                    }
                },
            ),
        ],
        aggregate={"input": 10, "output": 2, "cacheRead": 3, "total": 15},
    )
    usage = openclaw_sqlite.read_store_usage(store)
    assert usage.requests == 1
    assert usage.input_tokens == 10
    assert usage.aggregate_agrees is True


@pytest.mark.parametrize("session_id", ["  ", "\t", "\u3000", " s1 "])
def test_billed_session_requires_nonblank_text_without_normalizing(tmp_path: Path, session_id: str) -> None:
    usage = {"input": 10, "output": 2, "cacheRead": 3}
    store = _create_store(
        tmp_path / "openclaw-agent.sqlite",
        rows=[(session_id, 1, {"message": {"role": "assistant", "usage": usage}})],
        aggregate=usage,
    )
    if session_id == " s1 ":
        assert openclaw_sqlite.read_store_usage(store).session_id == session_id
    else:
        with pytest.raises(SqliteUsageError, match="missing or invalid session_id"):
            openclaw_sqlite.read_store_usage(store)


@pytest.mark.parametrize("bad_session", [None, "", b"raw-bytes"])
def test_sqlite_rejects_missing_or_nonstring_session_id(
    tmp_path: Path, bad_session: object
) -> None:
    store = _create_store(
        tmp_path / "openclaw-agent.sqlite",
        rows=[
            (
                bad_session,
                1,
                {
                    "message": {
                        "role": "assistant",
                        "usage": {"input": 10, "output": 2, "cacheRead": 3},
                    }
                },
            ),
            (
                "s1",
                2,
                {
                    "message": {
                        "role": "assistant",
                        "usage": {"input": 4, "output": 1, "cacheRead": 0},
                    }
                },
            ),
        ],
    )
    with pytest.raises(SqliteUsageError, match="missing or invalid session_id"):
        openclaw_sqlite.read_store_usage(store)


def test_read_profiles_usage_wraps_oserror_in_sqlite_usage_error(
    tmp_path: Path,
) -> None:
    profiles_root = tmp_path / "profiles"
    profiles_root.mkdir()
    profile = profiles_root / "inst-1"
    profile.mkdir()

    with (
        patch.object(Path, "iterdir", side_effect=PermissionError(13, "denied")),
        pytest.raises(SqliteUsageError, match="cannot access profiles root"),
    ):
        openclaw_sqlite.read_profiles_usage(profiles_root)

    with (
        patch.object(
            openclaw_sqlite,
            "find_agent_stores",
            side_effect=PermissionError(13, "denied"),
        ),
        pytest.raises(SqliteUsageError, match="cannot scan profile"),
    ):
        openclaw_sqlite.read_profiles_usage(profiles_root)


def test_sqlite_skips_deep_event_rows(tmp_path: Path) -> None:
    store = _create_store(
        tmp_path / "openclaw-agent.sqlite",
        rows=[
            (
                "s1",
                1,
                {
                    "message": {
                        "role": "assistant",
                        "usage": {"input": 10, "output": 2, "cacheRead": 3},
                    }
                },
            )
        ],
        aggregate={"input": 10, "output": 2, "cacheRead": 3, "total": 15},
    )
    deep = "[" * 10000 + "]" * 10000
    with sqlite3.connect(store) as connection:
        connection.execute(
            "INSERT INTO transcript_events VALUES (?, ?, ?, ?)",
            ("s1", 2, deep, "2026-12-21T00:00:00Z"),
        )
        connection.execute("INSERT INTO trajectory_runtime_events VALUES (?)", (deep,))

    usage = openclaw_sqlite.read_store_usage(store)

    assert usage.requests == 1
    assert usage.input_tokens == 10
    assert usage.aggregate_agrees is True
