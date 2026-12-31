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

"""Tests for OpenClaw SQLite fallback in tokenless evidence collection."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest

from swe_runner.agents.openclaw import tokenless_evidence
from swe_runner.agents.openclaw.headroom_evidence import write_headroom_evidence
from swe_runner.agents.openclaw.tokenless_evidence import write_tokenless_evidence


def _exec_event(
    command: str, *, extra_tools: list[dict[str, object]] | None = None, **extra: object
) -> dict[str, object]:
    content: list[dict[str, object]] = [{"type": "toolCall", "name": "exec", "arguments": {"command": command}}]
    if extra_tools:
        content.extend(extra_tools)
    return {**extra, "message": {"role": "assistant", "content": content}}


def _tool_result_event() -> dict[str, object]:
    return {"message": {"role": "toolResult", "content": [{"type": "text", "text": "ok"}]}}


def _make_profile(root: Path) -> tuple[dict[str, str], Path]:
    profile_dir, workspace_root = root / "profile", root / "workspace"
    config_path = profile_dir / "openclaw.json"
    sessions_dir = profile_dir / "agents" / "case-1" / "sessions"
    extension_dir = profile_dir / "extensions" / "tokenless"
    tokenless_bin = workspace_root / ".runner" / "tokenless" / "bin" / "tokenless"

    for path in (sessions_dir, extension_dir, tokenless_bin.parent):
        path.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps({"plugins": {"entries": {"tokenless": {"enabled": True}}}}), encoding="utf-8")
    (extension_dir / "openclaw.plugin.json").write_text(json.dumps({"id": "tokenless"}), encoding="utf-8")
    tokenless_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    (sessions_dir / "session-1.trajectory.jsonl").write_text(
        json.dumps(
            {
                "type": "trace.metadata",
                "data": {
                    "plugins": {
                        "importedRuntimePluginIds": ["tokenless"],
                        "entries": [{"id": "tokenless", "status": "loaded", "activated": True}],
                    }
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    store = profile_dir / "agents" / "case-1" / "agent" / "openclaw-agent.sqlite"
    metadata = {
        "agent_id": "case-1",
        "session_id": "session-1",
        "openclaw_profile_dir": str(profile_dir),
        "openclaw_config_path": str(config_path),
        "openclaw_workspace_root": str(workspace_root),
    }
    return metadata, store


def _write_sqlite_events(store: Path, rows: list[tuple[object, object, int]]) -> None:
    store.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(store)) as connection, connection:
        connection.execute("CREATE TABLE transcript_events (session_id TEXT, event_json BLOB, seq INTEGER)")
        connection.executemany("INSERT INTO transcript_events VALUES (?, ?, ?)", rows)


def test_sqlite_only_profile_counts_rtk_exec_and_escapes_percent_encoded_paths(tmp_path: Path) -> None:
    metadata, store = _make_profile(tmp_path / "run%20A")
    neighbor_store = tmp_path / "run A" / store.relative_to(tmp_path / "run%20A")
    rtk_cmd = "cd /testbed && env TOKENLESS_AGENT_ID=openclaw /workspace/.runner/tokenless/bin/tokenless rtk git diff"
    plain_cmd = "git status"

    _write_sqlite_events(
        store,
        [
            (
                "session-1",
                json.dumps(_exec_event(rtk_cmd, extra_tools=[{"type": "toolCall", "name": "read", "arguments": {}}])),
                1,
            ),
            ("session-1", json.dumps(_tool_result_event()), 2),
            ("session-1", "\ufeff" + json.dumps(_exec_event(plain_cmd)), 3),
            ("session-1", json.dumps(_exec_event("tokenless rtk ls", agent_id="other-agent")), 4),
            ("other-session", json.dumps(_exec_event("tokenless rtk pytest -q")), 5),
            ("other-session", json.dumps(_tool_result_event()), 6),
        ],
    )
    _write_sqlite_events(neighbor_store, [("session-1", json.dumps(_exec_event("git log --oneline")), 1)])

    updates = write_tokenless_evidence(
        output_dir=tmp_path / "run", instance_id="case-1", metadata=metadata, raw_output=""
    )
    assert (
        updates["openclaw_tokenless_plugin_loaded"],
        updates["openclaw_tokenless_hook_seen"],
        updates["openclaw_tokenless_evidence_strong"],
        updates["openclaw_tokenless_exec_tool_calls"],
    ) == ("true", "true", "true", "2")

    evidence = json.loads(Path(updates["openclaw_tokenless_evidence_path"]).read_text(encoding="utf-8"))
    assert evidence["strong"] is True
    assert evidence["reasons"]["hook_seen"] is True
    assert evidence["session"] == {
        "path": str(store),
        "exists": True,
        "source": "sqlite",
        "observation_status": "observed",
        "line_count": 3,
        "tool_call_count": 3,
        "exec_tool_call_count": 2,
        "tool_result_count": 1,
        "rtk_command_count": 1,
        "sample_exec_commands": [rtk_cmd, plain_cmd],
    }


def test_sqlite_malformed_rows_mark_partial_while_counting_valid_events(tmp_path: Path) -> None:
    metadata, store = _make_profile(tmp_path / "mixed")
    bom_blob = b"\xef\xbb\xbf" + json.dumps(_exec_event("tokenless rtk pytest -q")).encode("utf-8")
    _write_sqlite_events(
        store,
        [
            ("session-1", "{truncated", 1),
            ("session-1", "[1, 2]", 2),
            ("session-1", b"\xff\xfeinvalid", 3),
            ("session-1", bom_blob, 4),
        ],
    )

    updates = write_tokenless_evidence(
        output_dir=tmp_path / "run-mixed", instance_id="case-1", metadata=metadata, raw_output=""
    )
    evidence = json.loads(Path(updates["openclaw_tokenless_evidence_path"]).read_text(encoding="utf-8"))
    assert (updates["openclaw_tokenless_exec_tool_calls"], updates["openclaw_tokenless_hook_seen"]) == ("1", "true")
    assert (evidence["session"]["source"], evidence["session"]["observation_status"]) == ("sqlite", "partial")
    assert (evidence["session"]["line_count"], evidence["session"]["rtk_command_count"]) == (1, 1)

    all_bad_meta, all_bad_store = _make_profile(tmp_path / "all-bad")
    _write_sqlite_events(all_bad_store, [("session-1", b"\xff\xfeinvalid", 1), ("session-1", "null", 2)])
    bad_updates = write_tokenless_evidence(
        output_dir=tmp_path / "run-bad", instance_id="case-1", metadata=all_bad_meta, raw_output=""
    )
    bad_evidence = json.loads(Path(bad_updates["openclaw_tokenless_evidence_path"]).read_text(encoding="utf-8"))
    assert (bad_updates["openclaw_tokenless_exec_tool_calls"], bad_updates["openclaw_tokenless_hook_seen"]) == (
        "0",
        "false",
    )
    assert (
        bad_evidence["session"]["source"],
        bad_evidence["session"]["observation_status"],
        bad_evidence["session"]["exists"],
    ) == (
        "sqlite",
        "partial",
        True,
    )


@pytest.mark.parametrize(
    ("declaration", "requested", "stored"),
    [
        ("TEXT", "session-1", "other-session"),
        ("TEXT COLLATE NOCASE", "session-1", "Session-1"),
        ("TEXT COLLATE RTRIM", "session-1", "session-1 "),
        ("NUMERIC", "001", 1),
    ],
)
def test_sqlite_excludes_mismatched_and_collation_variant_session_ids(
    tmp_path: Path, declaration: str, requested: str, stored: str | int
) -> None:
    metadata, store = _make_profile(tmp_path)
    metadata["session_id"] = requested
    store.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(store)) as connection, connection:
        connection.execute(f"CREATE TABLE transcript_events (session_id {declaration}, event_json TEXT)")
        connection.execute(
            "INSERT INTO transcript_events VALUES (?, ?)", (stored, json.dumps(_exec_event("tokenless rtk git status")))
        )

    updates = write_tokenless_evidence(
        output_dir=tmp_path / "run", instance_id="case-1", metadata=metadata, raw_output=""
    )
    evidence = json.loads(Path(updates["openclaw_tokenless_evidence_path"]).read_text(encoding="utf-8"))
    assert (
        updates["openclaw_tokenless_exec_tool_calls"],
        updates["openclaw_tokenless_hook_seen"],
        updates["openclaw_tokenless_evidence_strong"],
    ) == ("0", "false", "false")
    assert (evidence["session"]["observation_status"], evidence["session"]["exists"]) == ("unobservable", False)
    assert "source" not in evidence["session"]


@pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 31), reason="SQLite generated columns")
def test_sqlite_scopes_rows_using_generated_identity_columns(tmp_path: Path) -> None:
    metadata, store = _make_profile(tmp_path)
    store.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(store)) as connection, connection:
        connection.execute(
            "CREATE TABLE transcript_events (SESSION_ID TEXT, Event_Json TEXT, owner TEXT, INSTANCE_ID TEXT AS (owner) VIRTUAL)"
        )
        connection.execute(
            "INSERT INTO transcript_events VALUES ('session-1', ?, 'case-1')",
            (json.dumps(_exec_event("tokenless rtk git status")),),
        )
        connection.execute(
            "INSERT INTO transcript_events VALUES ('session-1', ?, 'case-2')",
            (json.dumps(_exec_event("tokenless rtk pytest -q")),),
        )

    updates = write_tokenless_evidence(
        output_dir=tmp_path / "run", instance_id="case-1", metadata=metadata, raw_output=""
    )
    evidence = json.loads(Path(updates["openclaw_tokenless_evidence_path"]).read_text(encoding="utf-8"))
    assert (updates["openclaw_tokenless_exec_tool_calls"], updates["openclaw_tokenless_hook_seen"]) == ("1", "true")
    assert (evidence["session"]["source"], evidence["session"]["rtk_command_count"]) == ("sqlite", 1)


@pytest.mark.parametrize(
    ("jsonl_payload", "expected_status"),
    [
        (json.dumps(_exec_event("git status")) + "\n", "observed"),
        (json.dumps(_exec_event("git status")) + "\n{truncated\n", "partial"),
    ],
)
def test_jsonl_takes_precedence_over_sqlite_when_both_exist(
    tmp_path: Path, jsonl_payload: str, expected_status: str
) -> None:
    metadata, store = _make_profile(tmp_path)
    session_file = Path(metadata["openclaw_profile_dir"]) / "agents" / "case-1" / "sessions" / "session-1.jsonl"
    session_file.write_text(jsonl_payload, encoding="utf-8")
    _write_sqlite_events(store, [("session-1", json.dumps(_exec_event("tokenless rtk git diff")), 1)])

    updates = write_tokenless_evidence(
        output_dir=tmp_path / "run", instance_id="case-1", metadata=metadata, raw_output=""
    )
    evidence = json.loads(Path(updates["openclaw_tokenless_evidence_path"]).read_text(encoding="utf-8"))
    assert (updates["openclaw_tokenless_exec_tool_calls"], updates["openclaw_tokenless_hook_seen"]) == ("1", "false")
    assert (evidence["session"]["source"], evidence["session"]["observation_status"], evidence["session"]["path"]) == (
        "jsonl",
        expected_status,
        str(session_file),
    )
    assert evidence["session"]["rtk_command_count"] == 0


@pytest.mark.parametrize("kind", ["corrupt", "missing_table", "directory", "symlink_to_fifo"])
def test_unusable_sqlite_store_degrades_cleanly_without_crashing(tmp_path: Path, kind: str) -> None:
    metadata, store = _make_profile(tmp_path)
    store.parent.mkdir(parents=True, exist_ok=True)
    if kind == "corrupt":
        store.write_bytes(b"not a sqlite database\x00\xff")
    elif kind == "missing_table":
        with closing(sqlite3.connect(store)) as connection, connection:
            connection.execute("CREATE TABLE other_events (id INTEGER)")
    elif kind == "directory":
        store.mkdir()
    elif kind == "symlink_to_fifo":
        if not hasattr(os, "mkfifo") or not hasattr(os, "symlink"):
            pytest.skip("FIFO symlinks require POSIX os.mkfifo and os.symlink")
        fifo = tmp_path / "trap.fifo"
        os.mkfifo(fifo)
        store.symlink_to(fifo)

    updates = write_tokenless_evidence(
        output_dir=tmp_path / "run", instance_id="case-1", metadata=metadata, raw_output=""
    )
    evidence = json.loads(Path(updates["openclaw_tokenless_evidence_path"]).read_text(encoding="utf-8"))
    assert (
        updates["openclaw_tokenless_exec_tool_calls"],
        updates["openclaw_tokenless_hook_seen"],
        updates["openclaw_tokenless_evidence_strong"],
    ) == ("0", "false", "false")
    assert (evidence["session"]["observation_status"], evidence["session"]["exists"]) == ("unobservable", False)


def test_jsonl_evidence_excludes_foreign_session_until_matching_header(tmp_path: Path) -> None:
    metadata, store = _make_profile(tmp_path)
    session = store.parent.parent / "sessions/session-1.jsonl"
    header = {"type": "session", "id": "session-1"}
    foreign = _exec_event("rtk git diff", extra_tools=[{"type": "toolCall", "name": "headroom_retrieve"}])
    rows = [
        header,
        _exec_event("git status"),
        {"type": "session", "id": "other"},
        foreign,
        _tool_result_event(),
        header,
        _exec_event("git log"),
    ]
    session.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    _write_sqlite_events(store, [("session-1", json.dumps(foreign), 1)])

    updates = write_tokenless_evidence(output_dir=tmp_path, instance_id="case-1", metadata=metadata, raw_output="")
    headroom = write_headroom_evidence(output_dir=tmp_path, instance_id="case-1", metadata=metadata)
    token = json.loads(Path(updates["openclaw_tokenless_evidence_path"]).read_text(encoding="utf-8"))["session"]
    proxy = json.loads(Path(headroom["openclaw_headroom_evidence_path"]).read_text(encoding="utf-8"))["session"]
    for summary in (token, proxy):
        assert summary["source"] == "jsonl"
        assert summary["observation_status"] == "partial"
        assert summary["tool_call_count"] == 2
    assert token["sample_exec_commands"] == ["git status", "git log"]
    assert token["tool_result_count"] == token["rtk_command_count"] == 0
    assert updates["openclaw_tokenless_hook_seen"] == updates["openclaw_tokenless_evidence_strong"] == "false"
    assert proxy["headroom_tool_call_count"] is None


@pytest.mark.parametrize(
    ("primary", "alias", "expected"),
    [("session_id", "sessionId", "session-1"), ("agent_id", "agentId", "case-1"), ("instance_id", "instanceId", "case-1")],
)
@pytest.mark.parametrize("conflict", ["other", 42])
def test_sqlite_event_requires_both_ids_to_agree(
    tmp_path: Path, primary: str, alias: str, expected: str, conflict: object
) -> None:
    metadata, store = _make_profile(tmp_path)
    retrieval = [{"type": "toolCall", "name": "headroom_retrieve"}]
    events = [
        _exec_event("git status"),
        _exec_event("rtk git diff", extra_tools=retrieval, **{primary: expected, alias: conflict}),
        _exec_event("rtk ls", **{primary: " ", alias: conflict}),
        _exec_event("rtk log", **{primary: conflict, alias: expected}),
        _exec_event("git log", **{primary: expected, alias: f" {expected} "}),
    ]
    _write_sqlite_events(store, [("session-1", json.dumps(event), i) for i, event in enumerate(events, 1)])

    updates = write_tokenless_evidence(output_dir=tmp_path, instance_id="case-1", metadata=metadata, raw_output="")
    headroom = write_headroom_evidence(output_dir=tmp_path, instance_id="case-1", metadata=metadata)
    token = json.loads(Path(updates["openclaw_tokenless_evidence_path"]).read_text(encoding="utf-8"))["session"]
    proxy = json.loads(Path(headroom["openclaw_headroom_evidence_path"]).read_text(encoding="utf-8"))["session"]
    assert updates["openclaw_tokenless_hook_seen"] == updates["openclaw_tokenless_evidence_strong"] == "false"
    assert token["sample_exec_commands"] == ["git status", "git log"]
    assert token["rtk_command_count"] == proxy["headroom_tool_call_count"] == 0
    assert token["tool_call_count"] == proxy["tool_call_count"] == 2


@pytest.mark.parametrize("wrong_id", ["session_id", "sessionId", "instance_id", "instanceId", "agent_id", "agentId"])
def test_jsonl_event_identity_only_filters_the_conflicting_row(tmp_path: Path, wrong_id: str) -> None:
    metadata, store = _make_profile(tmp_path)
    session = store.parent.parent / "sessions/session-1.jsonl"
    rows = [
        _exec_event("rtk git diff", **{wrong_id: "other"}),
        _exec_event("rtk git status", instanceId="case-1", agent_id="case-1", sessionId="session-1"),
    ]
    session.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    updates = write_tokenless_evidence(output_dir=tmp_path, instance_id="case-1", metadata=metadata, raw_output="")
    summary = json.loads(Path(updates["openclaw_tokenless_evidence_path"]).read_text(encoding="utf-8"))["session"]
    assert summary["sample_exec_commands"] == ["rtk git status"]
    assert updates["openclaw_tokenless_evidence_strong"] == "true"


def test_jsonl_repeated_header_keeps_ordinary_event_ids(tmp_path: Path) -> None:
    metadata, store = _make_profile(tmp_path)
    session = store.parent.parent / "sessions/session-1.jsonl"
    header = {"type": "session", "id": "session-1"}
    rows = [header, _exec_event("git status", id="a", parentId=None), header, _exec_event("rtk ls", id="b", parentId="a")]
    session.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    updates = write_tokenless_evidence(output_dir=tmp_path, instance_id="case-1", metadata=metadata, raw_output="")
    summary = json.loads(Path(updates["openclaw_tokenless_evidence_path"]).read_text(encoding="utf-8"))["session"]
    assert summary["observation_status"] == "observed"
    assert summary["line_count"] == 4
    assert summary["sample_exec_commands"] == ["git status", "rtk ls"]


@pytest.mark.parametrize("include_event_json_column", [True, False])
def test_sqlite_packed_event_zstd_recovers_rtk_exec_evidence(
    tmp_path: Path, include_event_json_column: bool
) -> None:
    zstd = pytest.importorskip("compression.zstd")
    metadata, store = _make_profile(tmp_path)
    rtk_cmd = "cd /testbed && env TOKENLESS_AGENT_ID=openclaw /workspace/.runner/tokenless/bin/tokenless rtk git diff"
    plain_cmd = "git status"

    packed_events = [
        (
            "session-1",
            1,
            json.dumps(_exec_event(rtk_cmd, extra_tools=[{"type": "toolCall", "name": "read", "arguments": {}}])).encode(
                "utf-8"
            ),
        ),
        ("session-1", 2, json.dumps(_tool_result_event()).encode("utf-8")),
        ("session-1", 3, b"\xef\xbb\xbf" + json.dumps(_exec_event(plain_cmd)).encode("utf-8")),
        ("session-1", 4, json.dumps(_exec_event("tokenless rtk ls", agent_id="other-agent")).encode("utf-8")),
        ("other-session", 5, json.dumps(_exec_event("tokenless rtk pytest -q")).encode("utf-8")),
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

    updates = write_tokenless_evidence(
        output_dir=tmp_path / "run", instance_id="case-1", metadata=metadata, raw_output=""
    )
    assert (
        updates["openclaw_tokenless_plugin_loaded"],
        updates["openclaw_tokenless_hook_seen"],
        updates["openclaw_tokenless_evidence_strong"],
        updates["openclaw_tokenless_exec_tool_calls"],
    ) == ("true", "true", "true", "2")

    evidence = json.loads(Path(updates["openclaw_tokenless_evidence_path"]).read_text(encoding="utf-8"))
    assert evidence["strong"] is True
    assert evidence["reasons"]["hook_seen"] is True
    assert evidence["session"] == {
        "path": str(store),
        "exists": True,
        "source": "sqlite",
        "observation_status": "observed",
        "line_count": 3,
        "tool_call_count": 3,
        "exec_tool_call_count": 2,
        "tool_result_count": 1,
        "rtk_command_count": 1,
        "sample_exec_commands": [rtk_cmd, plain_cmd],
    }


def test_sqlite_mixed_plain_and_packed_events_prefer_plain_json(tmp_path: Path) -> None:
    zstd = pytest.importorskip("compression.zstd")
    metadata, store = _make_profile(tmp_path)
    packed_rtk_raw = json.dumps(_exec_event("tokenless rtk pytest -q")).encode("utf-8")
    packed_result_raw = json.dumps(_tool_result_event()).encode("utf-8")

    store.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(store)) as connection, connection:
        connection.execute(
            "CREATE TABLE transcript_events "
            "(session_id TEXT, seq INTEGER, event_json TEXT, event_zstd BLOB, event_utf8_bytes INTEGER)"
        )
        # Prefer non-NULL event_json even if event_zstd/event_utf8_bytes are invalid.
        connection.execute(
            "INSERT INTO transcript_events VALUES (?, ?, ?, ?, ?)",
            ("session-1", 1, json.dumps(_exec_event("git status")), b"corrupt", 99999999),
        )
        connection.execute(
            "INSERT INTO transcript_events VALUES (?, ?, NULL, ?, ?)",
            ("session-1", 2, zstd.compress(packed_rtk_raw), len(packed_rtk_raw)),
        )
        connection.execute(
            "INSERT INTO transcript_events VALUES (?, ?, NULL, ?, ?)",
            ("session-1", 3, zstd.compress(packed_result_raw), len(packed_result_raw)),
        )

    updates = write_tokenless_evidence(
        output_dir=tmp_path / "run", instance_id="case-1", metadata=metadata, raw_output=""
    )
    evidence = json.loads(Path(updates["openclaw_tokenless_evidence_path"]).read_text(encoding="utf-8"))
    assert (
        updates["openclaw_tokenless_exec_tool_calls"],
        updates["openclaw_tokenless_hook_seen"],
        updates["openclaw_tokenless_evidence_strong"],
    ) == ("2", "true", "true")
    assert evidence["session"] == {
        "path": str(store),
        "exists": True,
        "source": "sqlite",
        "observation_status": "observed",
        "line_count": 3,
        "tool_call_count": 2,
        "exec_tool_call_count": 2,
        "tool_result_count": 1,
        "rtk_command_count": 1,
        "sample_exec_commands": ["git status", "tokenless rtk pytest -q"],
    }


@pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 31), reason="SQLite generated columns")
def test_sqlite_packed_event_zstd_scoped_by_generated_identity_columns(tmp_path: Path) -> None:
    zstd = pytest.importorskip("compression.zstd")
    metadata, store = _make_profile(tmp_path)
    raw = json.dumps(_exec_event("tokenless rtk git status")).encode("utf-8")

    store.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(store)) as connection, connection:
        connection.execute(
            "CREATE TABLE transcript_events "
            "(SESSION_ID TEXT, EVENT_ZSTD BLOB, Event_Utf8_Bytes INTEGER, "
            "owner TEXT, INSTANCE_ID TEXT AS (owner) VIRTUAL)"
        )
        connection.execute(
            "INSERT INTO transcript_events (SESSION_ID, EVENT_ZSTD, Event_Utf8_Bytes, owner) VALUES (?, ?, ?, ?)",
            ("session-1", zstd.compress(raw), len(raw), "case-1"),
        )
        # Foreign instance row with corrupt event_zstd must be skipped before unpacking.
        connection.execute(
            "INSERT INTO transcript_events (SESSION_ID, EVENT_ZSTD, Event_Utf8_Bytes, owner) VALUES (?, ?, ?, ?)",
            ("session-1", b"corrupt", 10, "case-2"),
        )

    updates = write_tokenless_evidence(
        output_dir=tmp_path / "run", instance_id="case-1", metadata=metadata, raw_output=""
    )
    evidence = json.loads(Path(updates["openclaw_tokenless_evidence_path"]).read_text(encoding="utf-8"))
    assert (updates["openclaw_tokenless_exec_tool_calls"], updates["openclaw_tokenless_hook_seen"]) == ("1", "true")
    assert (
        evidence["session"]["source"],
        evidence["session"]["observation_status"],
        evidence["session"]["rtk_command_count"],
    ) == ("sqlite", "observed", 1)


def test_sqlite_invalid_packed_frames_mark_partial_while_preserving_valid_rows(tmp_path: Path) -> None:
    zstd = pytest.importorskip("compression.zstd")
    valid_raw = json.dumps(_exec_event("tokenless rtk pytest -q")).encode("utf-8")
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
                ("session-1", 1, json.dumps(_exec_event("git status"))),
            )
            connection.execute(
                "INSERT INTO transcript_events VALUES (?, ?, NULL, ?, ?)",
                ("session-1", 2, valid_frame, len(valid_raw)),
            )
            connection.execute(
                "INSERT INTO transcript_events VALUES (?, ?, NULL, ?, ?)",
                ("session-1", 3, frame, size),
            )

        updates = write_tokenless_evidence(
            output_dir=case_dir / "run", instance_id="case-1", metadata=metadata, raw_output=""
        )
        evidence = json.loads(Path(updates["openclaw_tokenless_evidence_path"]).read_text(encoding="utf-8"))
        assert (
            updates["openclaw_tokenless_exec_tool_calls"],
            updates["openclaw_tokenless_hook_seen"],
            updates["openclaw_tokenless_evidence_strong"],
        ) == ("2", "true", "true"), name
        assert (
            evidence["session"]["source"],
            evidence["session"]["observation_status"],
            evidence["session"]["line_count"],
            evidence["session"]["rtk_command_count"],
        ) == ("sqlite", "partial", 2, 1), name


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
            ("session-1", 1, json.dumps(_exec_event("tokenless rtk git status"))),
        )
        connection.execute(
            "INSERT INTO transcript_events VALUES (?, ?, NULL, ?, ?)",
            ("session-1", 2, b"frame", size),
        )

    updates = write_tokenless_evidence(
        output_dir=tmp_path / "run-mixed", instance_id="case-1", metadata=mixed_meta, raw_output=""
    )
    evidence = json.loads(Path(updates["openclaw_tokenless_evidence_path"]).read_text(encoding="utf-8"))
    assert (updates["openclaw_tokenless_exec_tool_calls"], updates["openclaw_tokenless_hook_seen"]) == ("1", "true")
    assert (evidence["session"]["source"], evidence["session"]["observation_status"]) == ("sqlite", "partial")

    packed_only_meta, packed_only_store = _make_profile(tmp_path / "packed-only")
    packed_only_store.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(packed_only_store)) as connection, connection:
        connection.execute("CREATE TABLE transcript_events (session_id TEXT, event_zstd BLOB, event_utf8_bytes BLOB)")
        connection.execute("INSERT INTO transcript_events VALUES (?, ?, ?)", ("session-1", b"frame", size))

    only_updates = write_tokenless_evidence(
        output_dir=tmp_path / "run-only", instance_id="case-1", metadata=packed_only_meta, raw_output=""
    )
    only_evidence = json.loads(Path(only_updates["openclaw_tokenless_evidence_path"]).read_text(encoding="utf-8"))
    assert (only_updates["openclaw_tokenless_exec_tool_calls"], only_updates["openclaw_tokenless_hook_seen"]) == (
        "0",
        "false",
    )
    assert (
        only_evidence["session"]["source"],
        only_evidence["session"]["observation_status"],
        only_evidence["session"]["exists"],
    ) == ("sqlite", "partial", True)


def test_sqlite_packed_missing_size_column_marks_partial(tmp_path: Path) -> None:
    metadata, store = _make_profile(tmp_path)
    store.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(store)) as connection, connection:
        connection.execute("CREATE TABLE transcript_events (session_id TEXT, event_zstd BLOB)")
        connection.execute("INSERT INTO transcript_events VALUES (?, ?)", ("session-1", b"frame"))

    updates = write_tokenless_evidence(
        output_dir=tmp_path / "run", instance_id="case-1", metadata=metadata, raw_output=""
    )
    evidence = json.loads(Path(updates["openclaw_tokenless_evidence_path"]).read_text(encoding="utf-8"))
    assert (
        evidence["session"]["source"],
        evidence["session"]["observation_status"],
        evidence["session"]["exists"],
    ) == ("sqlite", "partial", True)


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
            ("session-1", 1, json.dumps(_exec_event("tokenless rtk git status"))),
        )
        connection.execute(
            "INSERT INTO transcript_events VALUES ('session-1', 2, NULL, zeroblob(4194305), 128)"
        )
        connection.execute(
            "INSERT INTO transcript_events VALUES ('session-1', 3, NULL, 'not-a-blob', 128)"
        )

    received_frames: list[object] = []
    real_unpack = tokenless_evidence._unpack_sqlite_event

    def _spy_unpack(frame: object, size: object) -> bytes | None:
        received_frames.append(frame)
        return real_unpack(frame, size)

    monkeypatch.setattr(tokenless_evidence, "_unpack_sqlite_event", _spy_unpack)

    updates = write_tokenless_evidence(
        output_dir=tmp_path / "run", instance_id="case-1", metadata=metadata, raw_output=""
    )
    evidence = json.loads(Path(updates["openclaw_tokenless_evidence_path"]).read_text(encoding="utf-8"))
    assert received_frames == [b"", b""]
    assert (updates["openclaw_tokenless_exec_tool_calls"], updates["openclaw_tokenless_hook_seen"]) == ("1", "true")
    assert (
        evidence["session"]["source"],
        evidence["session"]["observation_status"],
        evidence["session"]["line_count"],
        evidence["session"]["rtk_command_count"],
    ) == ("sqlite", "partial", 1, 1)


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
            "(session_id TEXT, seq INTEGER, event_json TEXT, event_zstd BLOB, event_utf8_bytes INTEGER)"
        )
        connection.execute(
            "INSERT INTO transcript_events VALUES (?, ?, ?, NULL, NULL)",
            ("session-1", 1, json.dumps(_exec_event("tokenless rtk git status"))),
        )
        connection.execute(
            "INSERT INTO transcript_events VALUES (?, ?, NULL, ?, ?)",
            ("session-1", 2, b"\x28\xb5\x2f\xfdpacked", 64),
        )

    mixed_updates = write_tokenless_evidence(
        output_dir=tmp_path / "run-mixed", instance_id="case-1", metadata=mixed_meta, raw_output=""
    )
    mixed_evidence = json.loads(Path(mixed_updates["openclaw_tokenless_evidence_path"]).read_text(encoding="utf-8"))
    assert (mixed_updates["openclaw_tokenless_exec_tool_calls"], mixed_updates["openclaw_tokenless_hook_seen"]) == (
        "1",
        "true",
    )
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

    only_updates = write_tokenless_evidence(
        output_dir=tmp_path / "run-only", instance_id="case-1", metadata=packed_only_meta, raw_output=""
    )
    only_evidence = json.loads(Path(only_updates["openclaw_tokenless_evidence_path"]).read_text(encoding="utf-8"))
    assert (only_updates["openclaw_tokenless_exec_tool_calls"], only_updates["openclaw_tokenless_hook_seen"]) == (
        "0",
        "false",
    )
    assert (
        only_evidence["session"]["source"],
        only_evidence["session"]["observation_status"],
        only_evidence["session"]["exists"],
    ) == ("sqlite", "partial", True)


def test_sqlite_compound_command_rtk_call_marks_strong_evidence(tmp_path: Path) -> None:
    metadata, store = _make_profile(tmp_path / "compound")
    loop_cmd = "while rtk git status; do sleep 1; done"
    function_cmd = "function run { tokenless rtk pytest -q; }"
    _write_sqlite_events(
        store,
        [
            ("session-1", json.dumps(_exec_event(loop_cmd)), 1),
            ("session-1", json.dumps(_tool_result_event()), 2),
            ("session-1", json.dumps(_exec_event(function_cmd)), 3),
            ("session-1", json.dumps(_exec_event('while read -r rtk; do echo "$rtk"; done')), 4),
        ],
    )

    updates = write_tokenless_evidence(
        output_dir=tmp_path / "run-compound", instance_id="case-1", metadata=metadata, raw_output=""
    )

    assert (
        updates["openclaw_tokenless_exec_tool_calls"],
        updates["openclaw_tokenless_hook_seen"],
        updates["openclaw_tokenless_evidence_strong"],
    ) == ("3", "true", "true")
    evidence = json.loads(Path(updates["openclaw_tokenless_evidence_path"]).read_text(encoding="utf-8"))
    assert (evidence["session"]["source"], evidence["session"]["rtk_command_count"]) == ("sqlite", 2)
    assert evidence["session"]["observation_status"] == "observed"


@pytest.mark.parametrize("source", ["jsonl", "sqlite"])
def test_session_evidence_counts_only_calls_from_assistant_turns(tmp_path: Path, source: str) -> None:
    metadata, store = _make_profile(tmp_path)
    retrieval = {"type": "toolCall", "name": "headroom_retrieve"}
    quoted = _exec_event("rtk git diff", extra_tools=[retrieval], type="custom")
    content = [retrieval, {"type": "toolCall", "name": "exec", "arguments": {"command": "rtk ls"}}]
    events = [
        _exec_event("git status", type="message"),
        quoted,
        {"type": "custom", **_tool_result_event()},
        {"type": "message", "message": {"role": "user", "content": content}},
        {"role": "system", "message": {"content": content}},
        {"role": "assistant", "message": {"role": "user", "content": content}},
        {"message": {"role": None, "content": content}},
        {"message": {"role": "toolResult", "content": content}},
        {"message": {"content": [{"type": "toolCall", "name": "read"}]}},
    ]
    if source == "jsonl":
        session = store.parent.parent / "sessions/session-1.jsonl"
        session.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
    else:
        _write_sqlite_events(store, [("session-1", json.dumps(event), i) for i, event in enumerate(events, 1)])

    updates = write_tokenless_evidence(output_dir=tmp_path, instance_id="case-1", metadata=metadata, raw_output="")
    headroom = write_headroom_evidence(output_dir=tmp_path, instance_id="case-1", metadata=metadata)
    token = json.loads(Path(updates["openclaw_tokenless_evidence_path"]).read_text(encoding="utf-8"))["session"]
    proxy = json.loads(Path(headroom["openclaw_headroom_evidence_path"]).read_text(encoding="utf-8"))["session"]
    for summary in (token, proxy):
        assert summary["source"] == source
        assert summary["line_count"] == len(events)
        assert summary["tool_call_count"] == 2
    assert token["tool_result_count"] == 1
    assert token["sample_exec_commands"] == ["git status"]
    assert token["rtk_command_count"] == proxy["headroom_tool_call_count"] == 0
    assert updates["openclaw_tokenless_hook_seen"] == updates["openclaw_tokenless_evidence_strong"] == "false"
