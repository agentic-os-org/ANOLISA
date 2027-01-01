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

"""Offline SQLite event_zstd regression tests for OpenClaw Headroom evidence."""

from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest

from swe_runner.agents.openclaw import headroom_evidence
from swe_runner.agents.openclaw.headroom_evidence import write_headroom_evidence
from swe_runner.agents.openclaw.headroom_proxy import proxy_compression_delta


def _counters(*, total: int, compressed: int) -> dict[str, object]:
    return {
        "proxy_url": "http://127.0.0.1:8801",
        "reachable": True,
        "error": None,
        "requests_total": total,
        "requests_compressed": compressed,
        "tokens_removed": 0,
        "tokens_before": 0,
    }


def _compressing_delta() -> dict[str, object]:
    return proxy_compression_delta(_counters(total=0, compressed=0), _counters(total=12, compressed=9))


def _make_profile(tmp_path: Path, *, agent_id: str = "case-1", session_id: str = "session-1") -> tuple[dict[str, str], Path]:
    profile_dir = tmp_path / "profile"
    extension_dir = profile_dir / "extensions" / "headroom"
    extension_dir.mkdir(parents=True)
    (extension_dir / "openclaw.plugin.json").write_text('{"id":"headroom"}', encoding="utf-8")

    config_path = profile_dir / "openclaw.json"
    config_path.write_text(
        json.dumps(
            {
                "plugins": {
                    "entries": {"headroom": {"enabled": True}},
                    "slots": {"contextEngine": "headroom"},
                }
            }
        ),
        encoding="utf-8",
    )

    store = profile_dir / "agents" / agent_id / "agent" / "openclaw-agent.sqlite"
    metadata = {
        "agent_id": agent_id,
        "session_id": session_id,
        "openclaw_profile_dir": str(profile_dir),
        "openclaw_config_path": str(config_path),
    }
    return metadata, store


def _tool_event(
    *tool_names: str,
    agent_id: str | None = None,
    instance_id: str | None = None,
    timestamp_ns: int | None = None,
) -> dict[str, object]:
    content: list[dict[str, object]] = [{"type": "toolCall", "name": name, "arguments": {}} for name in tool_names]
    payload: dict[str, object] = {
        "message": {
            "role": "assistant",
            "content": content,
        }
    }
    if agent_id is not None:
        payload["agent_id"] = agent_id
    if instance_id is not None:
        payload["instance_id"] = instance_id
    if timestamp_ns is not None:
        payload["timestamp_ns"] = timestamp_ns
    return payload


@pytest.mark.parametrize("include_event_json_column", [True, False])
def test_sqlite_packed_event_zstd_recovers_headroom_evidence(
    tmp_path: Path, include_event_json_column: bool
) -> None:
    zstd = pytest.importorskip("compression.zstd")
    metadata, store = _make_profile(tmp_path)

    packed_events = [
        ("session-1", 1, json.dumps(_tool_event("headroom_retrieve", "read")).encode("utf-8")),
        ("session-1", 2, b"\xef\xbb\xbf" + json.dumps(_tool_event("headroom_retrieve")).encode("utf-8")),
        ("session-1", 3, json.dumps({"message": {"role": "assistant", "content": [{"type": "text", "text": "ok"}]}}).encode("utf-8")),
        ("session-1", 4, json.dumps(_tool_event("headroom_retrieve", agent_id="other-agent")).encode("utf-8")),
        ("session-1", 5, json.dumps(_tool_event("headroom_retrieve", instance_id="other-case")).encode("utf-8")),
        ("other-session", 6, json.dumps(_tool_event("headroom_retrieve")).encode("utf-8")),
    ]

    store.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(store)) as connection, connection:
        if include_event_json_column:
            connection.execute(
                "CREATE TABLE transcript_events "
                "(session_id TEXT, seq INTEGER, event_json TEXT, event_zstd BLOB, event_utf8_bytes INTEGER)"
            )
            connection.executemany(
                "INSERT INTO transcript_events VALUES (?, ?, NULL, ?, ?)",
                [(sid, seq, zstd.compress(raw), len(raw)) for sid, seq, raw in packed_events],
            )
        else:
            connection.execute(
                "CREATE TABLE transcript_events "
                "(session_id TEXT, seq INTEGER, event_zstd BLOB, event_utf8_bytes INTEGER)"
            )
            connection.executemany(
                "INSERT INTO transcript_events VALUES (?, ?, ?, ?)",
                [(sid, seq, zstd.compress(raw), len(raw)) for sid, seq, raw in packed_events],
            )

    updates = write_headroom_evidence(
        output_dir=tmp_path / "run",
        instance_id="case-1",
        metadata=metadata,
        proxy_delta=_compressing_delta(),
    )
    assert (
        updates["openclaw_headroom_evidence_strong"],
        updates["openclaw_headroom_context_engine_active"],
        updates["openclaw_headroom_proxy_compression_observed"],
    ) == ("true", "true", "true")

    evidence = json.loads(Path(updates["openclaw_headroom_evidence_path"]).read_text(encoding="utf-8"))
    assert evidence["strong"] is True
    assert evidence["reasons"]["headroom_tool_call_count"] == 2
    assert evidence["session"] == {
        "path": str(store),
        "exists": True,
        "source": "sqlite",
        "observation_status": "observed",
        "line_count": 3,
        "tool_call_count": 3,
        "headroom_tool_call_count": 2,
    }


def test_sqlite_mixed_plain_and_packed_events_prefer_plain_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    zstd = pytest.importorskip("compression.zstd")
    metadata, store = _make_profile(tmp_path)
    packed_raw = json.dumps(_tool_event("headroom_retrieve")).encode("utf-8")

    store.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(store)) as connection, connection:
        connection.execute(
            "CREATE TABLE transcript_events "
            "(session_id TEXT, seq INTEGER, event_json TEXT, event_zstd BLOB, event_utf8_bytes INTEGER)"
        )
        # Prefer non-NULL event_json even when event_zstd/event_utf8_bytes are invalid or oversized.
        connection.execute(
            "INSERT INTO transcript_events VALUES (?, ?, ?, ?, ?)",
            ("session-1", 1, json.dumps(_tool_event("headroom_retrieve")), b"corrupt", 99999999),
        )
        connection.execute(
            "INSERT INTO transcript_events VALUES ('session-1', 2, ?, zeroblob(4194305), 128)",
            (json.dumps(_tool_event("read")),),
        )
        connection.execute(
            "INSERT INTO transcript_events VALUES (?, ?, NULL, ?, ?)",
            ("session-1", 3, zstd.compress(packed_raw), len(packed_raw)),
        )

    unpacked_count = 0
    real_unpack = headroom_evidence._unpack_sqlite_event

    def _spy_unpack(frame: object, size: object) -> bytes | None:
        nonlocal unpacked_count
        unpacked_count += 1
        return real_unpack(frame, size)

    monkeypatch.setattr(headroom_evidence, "_unpack_sqlite_event", _spy_unpack)

    updates = write_headroom_evidence(
        output_dir=tmp_path / "run",
        instance_id="case-1",
        metadata=metadata,
        proxy_delta=_compressing_delta(),
    )
    evidence = json.loads(Path(updates["openclaw_headroom_evidence_path"]).read_text(encoding="utf-8"))
    assert unpacked_count == 1
    assert evidence["reasons"]["headroom_tool_call_count"] == 2
    assert evidence["session"] == {
        "path": str(store),
        "exists": True,
        "source": "sqlite",
        "observation_status": "observed",
        "line_count": 3,
        "tool_call_count": 3,
        "headroom_tool_call_count": 2,
    }


def test_sqlite_packed_event_zstd_applies_window_timestamp_filtering(tmp_path: Path) -> None:
    zstd = pytest.importorskip("compression.zstd")
    metadata, store = _make_profile(tmp_path)
    metadata.update({"started_at_ns": "1000", "ended_at_ns": "2000"})

    before_raw = json.dumps(_tool_event("headroom_retrieve", timestamp_ns=999)).encode("utf-8")
    in_json_ts_raw = json.dumps(_tool_event("headroom_retrieve", timestamp_ns=1500)).encode("utf-8")
    in_row_ts_raw = json.dumps(_tool_event("headroom_retrieve")).encode("utf-8")
    after_raw = json.dumps(_tool_event("headroom_retrieve", timestamp_ns=2001)).encode("utf-8")
    missing_ts_raw = json.dumps(_tool_event("headroom_retrieve")).encode("utf-8")
    plain_in_window = json.dumps(_tool_event("read", timestamp_ns=1800))

    store.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(store)) as connection, connection:
        connection.execute(
            "CREATE TABLE transcript_events "
            "(session_id TEXT, seq INTEGER, created_at_ns TEXT, created_at TEXT, timestamp TEXT, "
            "event_json TEXT, event_zstd BLOB, event_utf8_bytes INTEGER)"
        )
        # Before window (JSON timestamp).
        connection.execute(
            "INSERT INTO transcript_events VALUES ('session-1', 1, NULL, NULL, NULL, NULL, ?, ?)",
            (zstd.compress(before_raw), len(before_raw)),
        )
        # Inside window (JSON timestamp), tolerating non-UTF-8 row timestamp TEXT.
        connection.execute(
            "INSERT INTO transcript_events VALUES ('session-1', 2, NULL, CAST(X'fffe' AS TEXT), NULL, NULL, ?, ?)",
            (zstd.compress(in_json_ts_raw), len(in_json_ts_raw)),
        )
        # Inside window via secondary row timestamp after non-UTF-8 primary timestamp columns.
        connection.execute(
            "INSERT INTO transcript_events VALUES "
            "('session-1', 3, CAST(X'fffe' AS TEXT), CAST(X'fffe' AS TEXT), "
            "'1970-01-01T00:00:00.000001500Z', NULL, ?, ?)",
            (zstd.compress(in_row_ts_raw), len(in_row_ts_raw)),
        )
        # After window (JSON timestamp).
        connection.execute(
            "INSERT INTO transcript_events VALUES ('session-1', 4, NULL, NULL, NULL, NULL, ?, ?)",
            (zstd.compress(after_raw), len(after_raw)),
        )
        # Missing usable timestamp under an active window -> excluded cleanly.
        connection.execute(
            "INSERT INTO transcript_events VALUES "
            "('session-1', 5, CAST(X'fffe' AS TEXT), NULL, NULL, NULL, ?, ?)",
            (zstd.compress(missing_ts_raw), len(missing_ts_raw)),
        )
        # Plain JSON event inside window.
        connection.execute(
            "INSERT INTO transcript_events VALUES ('session-1', 6, NULL, NULL, NULL, ?, NULL, NULL)",
            (plain_in_window,),
        )

    updates = write_headroom_evidence(output_dir=tmp_path / "run", instance_id="case-1", metadata=metadata)
    evidence = json.loads(Path(updates["openclaw_headroom_evidence_path"]).read_text(encoding="utf-8"))
    assert evidence["reasons"]["headroom_tool_call_count"] == 2
    assert evidence["session"] == {
        "path": str(store),
        "exists": True,
        "source": "sqlite",
        "observation_status": "observed",
        "line_count": 3,
        "tool_call_count": 3,
        "headroom_tool_call_count": 2,
    }


@pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 31), reason="SQLite generated columns")
def test_sqlite_packed_event_zstd_scoped_by_generated_identity_and_timestamp_columns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    zstd = pytest.importorskip("compression.zstd")
    metadata, store = _make_profile(tmp_path)
    metadata.update({"started_at_ns": "1000", "ended_at_ns": "2000"})
    raw = json.dumps(_tool_event("headroom_retrieve")).encode("utf-8")

    store.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(store)) as connection, connection:
        connection.execute(
            "CREATE TABLE transcript_events "
            "(SESSION_ID TEXT, EVENT_ZSTD BLOB, Event_Utf8_Bytes INTEGER, "
            "raw_agent TEXT, raw_owner TEXT, raw_ts INTEGER, "
            "AGENT_ID TEXT AS (raw_agent) VIRTUAL, "
            "INSTANCE_ID TEXT AS (raw_owner) VIRTUAL, "
            "CREATED_AT_NS INTEGER AS (raw_ts) VIRTUAL)"
        )
        # Matching row inside generated window.
        connection.execute(
            "INSERT INTO transcript_events "
            "(SESSION_ID, EVENT_ZSTD, Event_Utf8_Bytes, raw_agent, raw_owner, raw_ts) VALUES (?, ?, ?, ?, ?, ?)",
            ("session-1", zstd.compress(raw), len(raw), "case-1", "case-1", 1500),
        )
        # Matching identity row outside generated window.
        connection.execute(
            "INSERT INTO transcript_events "
            "(SESSION_ID, EVENT_ZSTD, Event_Utf8_Bytes, raw_agent, raw_owner, raw_ts) VALUES (?, ?, ?, ?, ?, ?)",
            ("session-1", zstd.compress(raw), len(raw), "case-1", "case-1", 2500),
        )
        # Foreign agent/instance rows with corrupt event_zstd must be skipped before unpacking.
        connection.execute(
            "INSERT INTO transcript_events "
            "(SESSION_ID, EVENT_ZSTD, Event_Utf8_Bytes, raw_agent, raw_owner, raw_ts) VALUES (?, ?, ?, ?, ?, ?)",
            ("session-1", b"corrupt", 10, "other-agent", "case-1", 1500),
        )
        connection.execute(
            "INSERT INTO transcript_events "
            "(SESSION_ID, EVENT_ZSTD, Event_Utf8_Bytes, raw_agent, raw_owner, raw_ts) VALUES (?, ?, ?, ?, ?, ?)",
            ("session-1", b"corrupt", 10, "case-1", "case-2", 1500),
        )

    unpacked_count = 0
    real_unpack = headroom_evidence._unpack_sqlite_event

    def _spy_unpack(frame: object, size: object) -> bytes | None:
        nonlocal unpacked_count
        unpacked_count += 1
        return real_unpack(frame, size)

    monkeypatch.setattr(headroom_evidence, "_unpack_sqlite_event", _spy_unpack)

    updates = write_headroom_evidence(output_dir=tmp_path / "run", instance_id="case-1", metadata=metadata)
    evidence = json.loads(Path(updates["openclaw_headroom_evidence_path"]).read_text(encoding="utf-8"))
    assert unpacked_count == 2
    assert evidence["reasons"]["headroom_tool_call_count"] == 1
    assert evidence["session"] == {
        "path": str(store),
        "exists": True,
        "source": "sqlite",
        "observation_status": "observed",
        "line_count": 1,
        "tool_call_count": 1,
        "headroom_tool_call_count": 1,
    }


def test_sqlite_invalid_packed_frames_mark_partial_while_preserving_valid_rows(tmp_path: Path) -> None:
    zstd = pytest.importorskip("compression.zstd")
    valid_raw = json.dumps(_tool_event("headroom_retrieve")).encode("utf-8")
    valid_frame = zstd.compress(valid_raw)
    compressor = zstd.ZstdCompressor(options={zstd.CompressionParameter.window_log: 23})
    large_window_frame = compressor.compress(valid_raw) + compressor.flush()
    huge_int_raw = b'{"n": ' + b"9" * 5000 + b"}"

    cases: list[tuple[str, bytes, int]] = [
        ("truncated", valid_frame[:-1], len(valid_raw)),
        ("concatenated", valid_frame + valid_frame, len(valid_raw)),
        ("trailing_bytes", valid_frame + b"\x00", len(valid_raw)),
        ("corrupt", b"not-a-zstd-frame", len(valid_raw)),
        ("empty_blob", b"", len(valid_raw)),
        ("size_too_small", valid_frame, len(valid_raw) - 1),
        ("size_too_large", valid_frame, len(valid_raw) + 1),
        ("window_log_exceeded", large_window_frame, len(valid_raw)),
        ("non_utf8_payload", zstd.compress(b"\xff\xfe{}"), 4),
        ("non_dict_json", zstd.compress(b"[1, 2]"), 6),
        ("truncated_json", zstd.compress(b"{truncated"), 10),
        ("huge_int_json", zstd.compress(huge_int_raw), len(huge_int_raw)),
    ]

    for name, frame, size in cases:
        case_dir = tmp_path / name
        metadata, store = _make_profile(case_dir)
        store.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(store)) as connection, connection:
            connection.execute(
                "CREATE TABLE transcript_events "
                "(session_id TEXT, seq INTEGER, event_json TEXT, event_zstd BLOB, event_utf8_bytes INTEGER)"
            )
            connection.execute(
                "INSERT INTO transcript_events VALUES (?, ?, ?, NULL, NULL)",
                ("session-1", 1, json.dumps(_tool_event("read"))),
            )
            connection.execute(
                "INSERT INTO transcript_events VALUES (?, ?, NULL, ?, ?)",
                ("session-1", 2, valid_frame, len(valid_raw)),
            )
            connection.execute(
                "INSERT INTO transcript_events VALUES (?, ?, NULL, ?, ?)",
                ("session-1", 3, frame, size),
            )

        updates = write_headroom_evidence(output_dir=case_dir / "run", instance_id="case-1", metadata=metadata)
        evidence = json.loads(Path(updates["openclaw_headroom_evidence_path"]).read_text(encoding="utf-8"))
        assert evidence["reasons"]["headroom_tool_call_count"] == 1, name
        assert evidence["session"] == {
            "path": str(store),
            "exists": True,
            "source": "sqlite",
            "observation_status": "partial",
            "line_count": 2,
            "tool_call_count": 2,
            "headroom_tool_call_count": 1,
        }, name


@pytest.mark.parametrize("size", [None, 0, -1, 4_194_305, "64", 64.0, b"64"])
def test_sqlite_packed_invalid_event_utf8_bytes_marks_partial(tmp_path: Path, size: object) -> None:
    mixed_meta, mixed_store = _make_profile(tmp_path / "mixed")
    mixed_store.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(mixed_store)) as connection, connection:
        connection.execute(
            "CREATE TABLE transcript_events "
            "(session_id TEXT, seq INTEGER, event_json TEXT, event_zstd BLOB, event_utf8_bytes BLOB)"
        )
        connection.execute(
            "INSERT INTO transcript_events VALUES (?, ?, ?, NULL, NULL)",
            ("session-1", 1, json.dumps(_tool_event("headroom_retrieve"))),
        )
        connection.execute(
            "INSERT INTO transcript_events VALUES (?, ?, NULL, ?, ?)",
            ("session-1", 2, b"frame", size),
        )

    updates = write_headroom_evidence(output_dir=tmp_path / "run-mixed", instance_id="case-1", metadata=mixed_meta)
    evidence = json.loads(Path(updates["openclaw_headroom_evidence_path"]).read_text(encoding="utf-8"))
    assert evidence["reasons"]["headroom_tool_call_count"] == 1
    assert (
        evidence["session"]["source"],
        evidence["session"]["observation_status"],
        evidence["session"]["line_count"],
    ) == ("sqlite", "partial", 1)

    packed_only_meta, packed_only_store = _make_profile(tmp_path / "packed-only")
    packed_only_store.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(packed_only_store)) as connection, connection:
        connection.execute("CREATE TABLE transcript_events (session_id TEXT, event_zstd BLOB, event_utf8_bytes BLOB)")
        connection.execute("INSERT INTO transcript_events VALUES (?, ?, ?)", ("session-1", b"frame", size))

    only_updates = write_headroom_evidence(
        output_dir=tmp_path / "run-only", instance_id="case-1", metadata=packed_only_meta
    )
    only_evidence = json.loads(Path(only_updates["openclaw_headroom_evidence_path"]).read_text(encoding="utf-8"))
    assert only_evidence["reasons"]["headroom_tool_call_count"] is None
    assert (
        only_evidence["session"]["source"],
        only_evidence["session"]["observation_status"],
        only_evidence["session"]["exists"],
        only_evidence["session"]["line_count"],
    ) == ("sqlite", "partial", True, None)


def test_sqlite_packed_missing_size_column_null_and_non_utf8_text_cells_mark_partial(tmp_path: Path) -> None:
    missing_size_meta, missing_size_store = _make_profile(tmp_path / "missing-size")
    missing_size_store.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(missing_size_store)) as connection, connection:
        connection.execute("CREATE TABLE transcript_events (session_id TEXT, event_zstd BLOB)")
        connection.execute("INSERT INTO transcript_events VALUES (?, ?)", ("session-1", b"frame"))

    updates = write_headroom_evidence(
        output_dir=tmp_path / "run-missing-size", instance_id="case-1", metadata=missing_size_meta
    )
    evidence = json.loads(Path(updates["openclaw_headroom_evidence_path"]).read_text(encoding="utf-8"))
    assert (
        evidence["session"]["source"],
        evidence["session"]["observation_status"],
        evidence["session"]["exists"],
        evidence["session"]["line_count"],
    ) == ("sqlite", "partial", True, None)

    null_payload_meta, null_payload_store = _make_profile(tmp_path / "null-payload")
    null_payload_store.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(null_payload_store)) as connection, connection:
        connection.execute("CREATE TABLE transcript_events (session_id TEXT, event_zstd BLOB, event_utf8_bytes INTEGER)")
        connection.execute("INSERT INTO transcript_events VALUES ('session-1', NULL, NULL)")

    null_updates = write_headroom_evidence(
        output_dir=tmp_path / "run-null", instance_id="case-1", metadata=null_payload_meta
    )
    null_evidence = json.loads(Path(null_updates["openclaw_headroom_evidence_path"]).read_text(encoding="utf-8"))
    assert (
        null_evidence["session"]["source"],
        null_evidence["session"]["observation_status"],
        null_evidence["session"]["exists"],
        null_evidence["session"]["line_count"],
    ) == ("sqlite", "partial", True, None)

    non_utf8_meta, non_utf8_store = _make_profile(tmp_path / "non-utf8")
    non_utf8_store.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(non_utf8_store)) as connection, connection:
        connection.execute(
            "CREATE TABLE transcript_events "
            "(session_id TEXT, seq INTEGER, event_json TEXT, event_zstd BLOB, event_utf8_bytes TEXT)"
        )
        connection.execute(
            "INSERT INTO transcript_events VALUES (?, ?, ?, NULL, NULL)",
            ("session-1", 1, json.dumps(_tool_event("headroom_retrieve"))),
        )
        connection.execute(
            "INSERT INTO transcript_events VALUES "
            "('session-1', 2, NULL, CAST(X'fffe' AS TEXT), CAST(X'fffe' AS TEXT))"
        )

    non_utf8_updates = write_headroom_evidence(
        output_dir=tmp_path / "run-non-utf8", instance_id="case-1", metadata=non_utf8_meta
    )
    non_utf8_evidence = json.loads(
        Path(non_utf8_updates["openclaw_headroom_evidence_path"]).read_text(encoding="utf-8")
    )
    assert non_utf8_evidence["reasons"]["headroom_tool_call_count"] == 1
    assert (
        non_utf8_evidence["session"]["source"],
        non_utf8_evidence["session"]["observation_status"],
        non_utf8_evidence["session"]["line_count"],
    ) == ("sqlite", "partial", 1)


def test_sqlite_oversized_and_non_blob_event_zstd_bounded_in_sql_and_mark_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    metadata, store = _make_profile(tmp_path)
    store.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(store)) as connection, connection:
        connection.execute(
            "CREATE TABLE transcript_events "
            "(session_id TEXT, seq INTEGER, event_json TEXT, event_zstd BLOB, event_utf8_bytes INTEGER)"
        )
        connection.execute(
            "INSERT INTO transcript_events VALUES (?, ?, ?, NULL, NULL)",
            ("session-1", 1, json.dumps(_tool_event("headroom_retrieve"))),
        )
        connection.execute(
            "INSERT INTO transcript_events VALUES ('session-1', 2, NULL, zeroblob(4194305), 128)"
        )
        connection.execute(
            "INSERT INTO transcript_events VALUES ('session-1', 3, NULL, 'not-a-blob', 128)"
        )

    received_frames: list[object] = []
    real_unpack = headroom_evidence._unpack_sqlite_event

    def _spy_unpack(frame: object, size: object) -> bytes | None:
        received_frames.append(frame)
        return real_unpack(frame, size)

    monkeypatch.setattr(headroom_evidence, "_unpack_sqlite_event", _spy_unpack)

    updates = write_headroom_evidence(output_dir=tmp_path / "run", instance_id="case-1", metadata=metadata)
    evidence = json.loads(Path(updates["openclaw_headroom_evidence_path"]).read_text(encoding="utf-8"))
    assert received_frames == [b"", b""]
    assert evidence["reasons"]["headroom_tool_call_count"] == 1
    assert (
        evidence["session"]["source"],
        evidence["session"]["observation_status"],
        evidence["session"]["line_count"],
        evidence["session"]["tool_call_count"],
        evidence["session"]["headroom_tool_call_count"],
    ) == ("sqlite", "partial", 1, 1, 1)


def test_sqlite_missing_compression_zstd_degrades_to_partial_without_crashing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "compression", None)
    monkeypatch.setitem(sys.modules, "compression.zstd", None)

    mixed_meta, mixed_store = _make_profile(tmp_path / "mixed")
    mixed_store.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(mixed_store)) as connection, connection:
        connection.execute(
            "CREATE TABLE transcript_events "
            "(session_id TEXT, seq INTEGER, agent_id TEXT, event_json TEXT, event_zstd BLOB, event_utf8_bytes INTEGER)"
        )
        connection.execute(
            "INSERT INTO transcript_events VALUES (?, ?, ?, ?, NULL, NULL)",
            ("session-1", 1, "case-1", json.dumps(_tool_event("headroom_retrieve"))),
        )
        connection.execute(
            "INSERT INTO transcript_events VALUES (?, ?, ?, NULL, ?, ?)",
            ("session-1", 2, "case-1", b"\x28\xb5\x2f\xfdpacked", 64),
        )

    mixed_updates = write_headroom_evidence(
        output_dir=tmp_path / "run-mixed", instance_id="case-1", metadata=mixed_meta
    )
    mixed_evidence = json.loads(Path(mixed_updates["openclaw_headroom_evidence_path"]).read_text(encoding="utf-8"))
    assert mixed_evidence["reasons"]["headroom_tool_call_count"] == 1
    assert (
        mixed_evidence["session"]["source"],
        mixed_evidence["session"]["observation_status"],
        mixed_evidence["session"]["line_count"],
    ) == ("sqlite", "partial", 1)

    packed_only_meta, packed_only_store = _make_profile(tmp_path / "packed-only")
    packed_only_store.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(packed_only_store)) as connection, connection:
        connection.execute(
            "CREATE TABLE transcript_events (session_id TEXT, event_zstd BLOB, event_utf8_bytes INTEGER)"
        )
        connection.execute(
            "INSERT INTO transcript_events VALUES (?, ?, ?)",
            ("session-1", b"\x28\xb5\x2f\xfdpacked", 64),
        )

    only_updates = write_headroom_evidence(
        output_dir=tmp_path / "run-only", instance_id="case-1", metadata=packed_only_meta
    )
    only_evidence = json.loads(Path(only_updates["openclaw_headroom_evidence_path"]).read_text(encoding="utf-8"))
    assert only_evidence["reasons"]["headroom_tool_call_count"] is None
    assert (
        only_evidence["session"]["source"],
        only_evidence["session"]["observation_status"],
        only_evidence["session"]["exists"],
        only_evidence["session"]["line_count"],
    ) == ("sqlite", "partial", True, None)

    # Foreign agent row with packed event_zstd is skipped before unpacking even without compression.zstd.
    foreign_meta, foreign_store = _make_profile(tmp_path / "foreign")
    foreign_store.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(foreign_store)) as connection, connection:
        connection.execute(
            "CREATE TABLE transcript_events "
            "(session_id TEXT, seq INTEGER, agent_id TEXT, event_json TEXT, event_zstd BLOB, event_utf8_bytes INTEGER)"
        )
        connection.execute(
            "INSERT INTO transcript_events VALUES (?, ?, ?, ?, NULL, NULL)",
            ("session-1", 1, "case-1", json.dumps(_tool_event("headroom_retrieve"))),
        )
        connection.execute(
            "INSERT INTO transcript_events VALUES (?, ?, ?, NULL, ?, ?)",
            ("session-1", 2, "other-agent", b"\x28\xb5\x2f\xfdpacked", 64),
        )

    foreign_updates = write_headroom_evidence(
        output_dir=tmp_path / "run-foreign", instance_id="case-1", metadata=foreign_meta
    )
    foreign_evidence = json.loads(
        Path(foreign_updates["openclaw_headroom_evidence_path"]).read_text(encoding="utf-8")
    )
    assert foreign_evidence["reasons"]["headroom_tool_call_count"] == 1
    assert (
        foreign_evidence["session"]["source"],
        foreign_evidence["session"]["observation_status"],
        foreign_evidence["session"]["line_count"],
    ) == ("sqlite", "observed", 1)


def test_unpack_sqlite_event_rejects_bool_size_non_bytes_and_oversized_frame() -> None:
    assert headroom_evidence._unpack_sqlite_event(b"abc", True) is None
    assert headroom_evidence._unpack_sqlite_event(b"abc", False) is None
    assert headroom_evidence._unpack_sqlite_event("abc", 3) is None
    assert headroom_evidence._unpack_sqlite_event(b"x" * (headroom_evidence._MAX_EVENT_BYTES + 1), 16) is None
