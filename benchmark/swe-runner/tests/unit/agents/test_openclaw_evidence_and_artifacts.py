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

"""Regression tests for OpenClaw evidence probes and artifact path resolution."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest

from swe_runner.agents.openclaw import artifacts as openclaw_artifacts
from swe_runner.agents.openclaw.evidence_probes import (
    dir_probe,
    file_probe,
    iter_json_line_objects,
    plugin_config_probe,
    plugin_trajectory_probe,
    read_json_file,
    read_json_lines,
    safe_int,
)
from swe_runner.agents.openclaw.headroom_evidence import write_headroom_evidence
from swe_runner.agents.openclaw.tokenless_evidence import write_tokenless_evidence


def test_safe_int_excludes_booleans_and_preserves_integers() -> None:
    assert safe_int(True) == 0 and type(safe_int(True)) is int
    assert (safe_int(True, 7), safe_int(False, 7)) == (7, 7)
    assert (safe_int(0, 7), safe_int(42, 7), safe_int(-3, 7)) == (0, 42, -3)
    assert (safe_int("42", 9), safe_int(None, 9), safe_int(1.5, 9)) == (9, 9, 9)


@pytest.mark.parametrize(
    ("content", "status", "malformed", "items"),
    [
        (" \n\t\n", "clean", 0, ()),
        ("[]\n", "partial", 1, ()),
        ('null\n{"ok": 1}\n42\n', "partial", 2, ({"ok": 1},)),
    ],
)
def test_jsonl_counts_non_object_records_as_partial(
    tmp_path: Path, content: str, status: str, malformed: int, items: tuple[dict[str, int], ...]
) -> None:
    path = tmp_path / "session.jsonl"
    path.write_text(content, encoding="utf-8")

    result = read_json_lines(path)
    assert (result.status, result.malformed_lines, result.items) == (status, malformed, items)


def test_json_probes_tolerate_invalid_utf8_and_os_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    binary_file = tmp_path / "corrupt.json"
    binary_file.write_bytes(b"\xff\xfe\x00\x80")
    assert read_json_file(binary_file) == {"path": str(binary_file), "exists": True, "content": None}
    cfg = plugin_config_probe(binary_file, "headroom")
    assert (cfg["exists"], cfg["entry_enabled"], cfg["context_engine_slot"]) == (True, None, None)

    unreadable = tmp_path / "unreadable.json"
    unreadable.write_text('{"plugins": {}}', encoding="utf-8")
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **kw: (_ for _ in ()).throw(PermissionError("denied")))
    assert read_json_file(unreadable)["content"] is None
    assert plugin_config_probe(unreadable, "tokenless")["entry_enabled"] is None


def test_trajectory_stops_after_matching_metadata(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    trajectory = tmp_path / "session.trajectory.jsonl"
    trajectory.touch()
    metadata = {"type": "trace.metadata", "data": {"plugins": {"entries": [{"id": "tokenless", "status": "loaded"}]}}}

    class FirstRecordOnly(BytesIO):
        def readline(self, size: int = -1, /) -> bytes:
            assert self.tell() == 0, "trajectory reader consumed the tail after finding the plugin"
            return super().readline(size)

    handle = FirstRecordOnly(json.dumps(metadata).encode() + b"\n{}\n")
    monkeypatch.setattr(Path, "open", lambda *args, **kwargs: handle)
    assert plugin_trajectory_probe(trajectory, "tokenless")["status"] == "loaded"
    assert handle.closed


def test_jsonl_and_trajectory_probes_tolerate_os_and_decode_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trajectory = tmp_path / "session.trajectory.jsonl"
    meta = json.dumps(
        {
            "type": "trace.metadata",
            "data": {"plugins": {"importedRuntimePluginIds": ["tokenless"], "entries": [{"id": "tokenless", "status": "loaded"}]}},
        }
    )
    trajectory.write_bytes(b"\xff\xfeinvalid\n" + meta.encode("utf-8") + b"\n")
    parsed = plugin_trajectory_probe(trajectory, "tokenless")
    assert (parsed["exists"], parsed["imported"], parsed["status"]) == (True, True, "loaded")

    class _FailingHandle:
        def __init__(self) -> None:
            self._n = 0

        def __enter__(self) -> _FailingHandle:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def readline(self) -> str:
            self._n += 1
            if self._n == 1:
                return '{"ok": 1}\n'
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")

    monkeypatch.setattr(Path, "open", lambda self, *a, **kw: _FailingHandle())
    assert list(iter_json_line_objects(trajectory)) == [{"ok": 1}]

    def _raise_open(self: Path, *args: Any, **kwargs: Any) -> Any:
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "open", _raise_open)
    assert list(iter_json_line_objects(trajectory)) == []
    blocked = plugin_trajectory_probe(trajectory, "tokenless")
    assert (blocked["exists"], blocked["imported"], blocked["status"]) == (True, None, None)


def test_file_and_dir_probes_tolerate_none_stat_errors_and_symlink_loops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert file_probe(None) == {"path": None, "exists": False, "is_symlink": False, "realpath": None, "size": None}
    assert dir_probe(None) == {"path": None, "exists": False, "is_symlink": False, "realpath": None, "manifest_exists": False, "package_exists": False}
    loop = tmp_path / "self-loop"
    loop.symlink_to(loop)
    assert (file_probe(loop)["is_symlink"], file_probe(loop)["exists"], file_probe(loop)["size"]) == (True, False, None)
    assert (dir_probe(loop)["is_symlink"], dir_probe(loop)["exists"]) == (True, False)

    target = tmp_path / "blocked"
    target.write_text("hi", encoding="utf-8")
    monkeypatch.setattr(Path, "stat", lambda self, *a, **kw: (_ for _ in ()).throw(PermissionError("denied")))
    assert (file_probe(target)["exists"], file_probe(target)["size"]) == (False, None)
    assert (dir_probe(target)["exists"], dir_probe(target)["manifest_exists"]) == (False, False)


def test_openclaw_artifacts_optional_path_helpers_reject_blank_and_traversal(tmp_path: Path) -> None:
    resolve_fn = openclaw_artifacts.resolve_optional_path
    assert [resolve_fn(v) for v in (None, "", "   \t\n ", "/tmp/bad\x00path")] == [None, None, None, None]
    assert resolve_fn(f"  {tmp_path / 'profile'}  ") == tmp_path / "profile"

    blank = openclaw_artifacts.OpenClawArtifacts.from_metadata(
        {"openclaw_profile_dir": "   ", "openclaw_config_path": "", "openclaw_workspace_root": "\t"}
    )
    assert (blank.profile_dir_path, blank.config_file_path, blank.workspace_root_path) == (None, None, None)
    assert (blank.plugin_extension_dir("headroom"), blank.agent_sqlite_store("case-1")) == (None, None)
    assert (blank.session_file("case-1", "s1"), blank.trajectory_file("case-1", "s1")) == (None, None)
    assert blank.workspace_path(".runner", "tokenless", "injection.json") is None

    cfg = openclaw_artifacts.OpenClawArtifacts.from_metadata(
        {"openclaw_profile_dir": str(tmp_path / "profile"), "openclaw_config_path": str(tmp_path / "openclaw.json"), "openclaw_workspace_root": str(tmp_path / "workspace")}
    )
    assert cfg.plugin_extension_dir("tokenless") == tmp_path / "profile/extensions/tokenless"
    assert cfg.session_file("case-1", "sess-1") == tmp_path / "profile/agents/case-1/sessions/sess-1.jsonl"
    assert cfg.trajectory_file("case-1", "sess-1") == tmp_path / "profile/agents/case-1/sessions/sess-1.trajectory.jsonl"
    assert cfg.agent_sqlite_store("case-1") == tmp_path / "profile/agents/case-1/agent/openclaw-agent.sqlite"
    assert cfg.workspace_path(".runner", "tokenless", "bin", "tokenless") == tmp_path / "workspace/.runner/tokenless/bin/tokenless"
    assert (cfg.session_file("", "s1"), cfg.session_file("c1", " "), cfg.session_file("../x", "s1")) == (None, None, None)
    assert (cfg.trajectory_file("c1", "../x"), cfg.agent_sqlite_store("a/b")) == (None, None)
    assert set(cfg.to_metadata()) == {"openclaw_profile_dir", "openclaw_config_path", "openclaw_workspace_root"}


def _populate_decoy_cwd(cwd: Path, plugin_id: str) -> None:
    (cwd / "extensions" / plugin_id).mkdir(parents=True)
    (cwd / "extensions" / plugin_id / "openclaw.plugin.json").write_text(json.dumps({"id": plugin_id}), encoding="utf-8")
    sessions = cwd / "agents/case-1/sessions"
    sessions.mkdir(parents=True)
    (sessions / "session-1.trajectory.jsonl").write_text(
        json.dumps({"type": "trace.metadata", "data": {"plugins": {"importedRuntimePluginIds": [plugin_id], "entries": [{"id": plugin_id, "status": "loaded"}]}}}) + "\n",
        encoding="utf-8",
    )
    part = {"type": "toolCall", "name": "headroom_retrieve", "arguments": {}} if plugin_id == "headroom" else {"type": "toolCall", "name": "exec", "arguments": {"command": "rtk git status"}}
    (sessions / "session-1.jsonl").write_text(json.dumps({"message": {"role": "assistant", "content": [part]}}) + "\n", encoding="utf-8")
    store = cwd / "agents/case-1/agent/openclaw-agent.sqlite"
    store.parent.mkdir(parents=True)
    with closing(sqlite3.connect(store)) as conn, conn:
        conn.execute("CREATE TABLE transcript_events (session_id TEXT, event_json TEXT, seq INTEGER)")
        conn.execute("INSERT INTO transcript_events VALUES ('session-1', ?, 1)", (json.dumps({"message": {"content": [part]}}),))
    (cwd / ".runner/tokenless/bin").mkdir(parents=True)
    (cwd / ".runner/tokenless/bin/tokenless").write_text("#!/bin/sh\n", encoding="utf-8")
    (cwd / ".runner/tokenless/injection.json").write_text('{"mode": "decoy"}', encoding="utf-8")


@pytest.mark.parametrize("metadata", [{"agent_id": "case-1", "session_id": "session-1"}, {"agent_id": "case-1", "session_id": "session-1", "openclaw_profile_dir": "", "openclaw_config_path": "   "}])
def test_write_headroom_evidence_does_not_probe_cwd_for_blank_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, metadata: dict[str, str]
) -> None:
    _populate_decoy_cwd(tmp_path / "cwd", "headroom")
    monkeypatch.chdir(tmp_path / "cwd")
    updates = write_headroom_evidence(output_dir=tmp_path / "run", instance_id="case-1", metadata=metadata)
    ev = json.loads(Path(updates["openclaw_headroom_evidence_path"]).read_text(encoding="utf-8"))
    assert (updates["openclaw_headroom_evidence_strong"], updates["openclaw_headroom_plugin_loaded"]) == ("false", "unobservable")
    assert (ev["config"]["path"], ev["profile_extension"]["path"], ev["trajectory"]["path"], ev["session"]["path"]) == (None, None, None, None)
    assert (ev["session"]["source"], ev["reasons"]["profile_extension_present"], ev["reasons"]["plugin_loaded"], ev["reasons"]["headroom_tool_call_count"]) == ("unobservable", False, None, None)


@pytest.mark.parametrize("metadata", [{"agent_id": "case-1", "session_id": "session-1"}, {"agent_id": "case-1", "session_id": "session-1", "openclaw_profile_dir": "", "openclaw_config_path": " ", "openclaw_workspace_root": "\t"}])
def test_write_tokenless_evidence_does_not_probe_cwd_and_keeps_zero_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, metadata: dict[str, str]
) -> None:
    _populate_decoy_cwd(tmp_path / "cwd", "tokenless")
    monkeypatch.chdir(tmp_path / "cwd")
    updates = write_tokenless_evidence(output_dir=tmp_path / "run", instance_id="case-1", metadata=metadata, raw_output="plain")
    ev = json.loads(Path(updates["openclaw_tokenless_evidence_path"]).read_text(encoding="utf-8"))
    assert (updates["openclaw_tokenless_evidence_strong"], updates["openclaw_tokenless_plugin_loaded"], updates["openclaw_tokenless_hook_seen"], updates["openclaw_tokenless_exec_tool_calls"]) == ("false", "false", "false", "0")
    assert (ev["config"]["path"], ev["profile_extension"]["path"], ev["injected_binaries"]["tokenless"]["path"], ev["injection_manifest"]["path"], ev["trajectory"]["path"]) == (None, None, None, None, None)
    assert ev["reasons"]["exec_tool_calls"] == 0
    assert ev["session"] == {"path": None, "exists": False, "observation_status": "unobservable", "line_count": 0, "tool_call_count": 0, "exec_tool_call_count": 0, "tool_result_count": 0, "rtk_command_count": 0, "sample_exec_commands": []}


def test_evidence_writers_survive_corrupt_binary_config_and_manifest_files(tmp_path: Path) -> None:
    profile, workspace = tmp_path / "profile", tmp_path / "workspace"
    config, manifest, store = profile / "openclaw.json", workspace / ".runner/tokenless/injection.json", profile / "agents/case-1/agent/openclaw-agent.sqlite"
    for target, payload in ((config, b"\xff\xfe\x00cfg"), (manifest, b"\xff\xfe\x00man"), (store, b"\xff\xfe\x00db")):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
    meta = {"agent_id": "case-1", "session_id": "session-1", "openclaw_profile_dir": str(profile), "openclaw_config_path": str(config), "openclaw_workspace_root": str(workspace)}
    hr = json.loads(Path(write_headroom_evidence(output_dir=tmp_path / "run", instance_id="case-1", metadata=meta)["openclaw_headroom_evidence_path"]).read_text())
    tl = json.loads(Path(write_tokenless_evidence(output_dir=tmp_path / "run", instance_id="case-1", metadata=meta, raw_output="")["openclaw_tokenless_evidence_path"]).read_text())
    assert (hr["config"]["exists"], hr["config"]["entry_enabled"], hr["session"]["source"]) == (True, None, "unobservable")
    assert (tl["config"]["exists"], tl["injection_manifest"]["exists"], tl["injection_manifest"]["content"]) == (True, True, None)


def _write_headroom_session_fixture(tmp_path: Path, *, session_bytes: bytes | None, sqlite_rows: list[tuple[str, str, int]] | None = None) -> dict[str, str]:
    profile = tmp_path / "profile"
    sessions = profile / "agents/case-1/sessions"
    sessions.mkdir(parents=True)
    (profile / "extensions/headroom").mkdir(parents=True)
    (profile / "extensions/headroom/openclaw.plugin.json").write_text('{"id":"headroom"}', encoding="utf-8")
    cfg = profile / "openclaw.json"
    cfg.write_text(json.dumps({"plugins": {"entries": {"headroom": {"enabled": True}}, "slots": {"contextEngine": "headroom"}}}), encoding="utf-8")
    if session_bytes is not None:
        (sessions / "session-1.jsonl").write_bytes(session_bytes)
    if sqlite_rows is not None:
        store = profile / "agents/case-1/agent/openclaw-agent.sqlite"
        store.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(store)) as conn, conn:
            conn.execute("CREATE TABLE transcript_events (session_id TEXT, event_json TEXT, seq INTEGER)")
            conn.executemany("INSERT INTO transcript_events VALUES (?, ?, ?)", sqlite_rows)
    return {"agent_id": "case-1", "session_id": "session-1", "openclaw_profile_dir": str(profile), "openclaw_config_path": str(cfg)}


def test_headroom_distinguishes_clean_empty_read_failure_partial_read_and_negative_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_meta = _write_headroom_session_fixture(tmp_path / "empty", session_bytes=b"")
    empty_ev = json.loads(Path(write_headroom_evidence(output_dir=tmp_path / "run1", instance_id="case-1", metadata=empty_meta)["openclaw_headroom_evidence_path"]).read_text())
    assert (empty_ev["session"]["source"], empty_ev["session"]["observation_status"]) == ("jsonl", "observed")
    assert (empty_ev["session"]["line_count"], empty_ev["reasons"]["headroom_tool_call_count"]) == (0, 0)

    neg_line = json.dumps({"message": {"role": "assistant", "content": [{"type": "toolCall", "name": "read", "arguments": {}}]}}).encode() + b"\n"
    neg_meta = _write_headroom_session_fixture(tmp_path / "neg", session_bytes=neg_line)
    neg_ev = json.loads(Path(write_headroom_evidence(output_dir=tmp_path / "run2", instance_id="case-1", metadata=neg_meta)["openclaw_headroom_evidence_path"]).read_text())
    assert (neg_ev["session"]["source"], neg_ev["session"]["observation_status"]) == ("jsonl", "observed")
    assert (neg_ev["session"]["line_count"], neg_ev["session"]["tool_call_count"], neg_ev["reasons"]["headroom_tool_call_count"]) == (1, 1, 0)

    partial_meta = _write_headroom_session_fixture(tmp_path / "partial", session_bytes=neg_line + b'{"truncated": ')
    partial_ev = json.loads(Path(write_headroom_evidence(output_dir=tmp_path / "run3", instance_id="case-1", metadata=partial_meta)["openclaw_headroom_evidence_path"]).read_text())
    assert (partial_ev["session"]["source"], partial_ev["session"]["observation_status"]) == ("jsonl", "partial")
    assert (partial_ev["session"]["line_count"], partial_ev["session"]["tool_call_count"], partial_ev["reasons"]["headroom_tool_call_count"]) == (1, 1, None)

    fail_meta = _write_headroom_session_fixture(tmp_path / "fail", session_bytes=neg_line)
    real_open = Path.open
    monkeypatch.setattr(Path, "open", lambda self, *a, **kw: (_ for _ in ()).throw(PermissionError("denied")) if self.name == "session-1.jsonl" else real_open(self, *a, **kw))
    fail_ev = json.loads(Path(write_headroom_evidence(output_dir=tmp_path / "run4", instance_id="case-1", metadata=fail_meta)["openclaw_headroom_evidence_path"]).read_text())
    assert (fail_ev["session"]["source"], fail_ev["session"]["observation_status"]) == ("unobservable", "unobservable")
    assert (fail_ev["session"]["line_count"], fail_ev["reasons"]["headroom_tool_call_count"]) == (None, None)


def test_non_object_jsonl_remains_partial_in_evidence_writers(tmp_path: Path) -> None:
    sqlite_event = json.dumps({
        "message": {"content": [{"type": "toolCall", "name": "headroom_retrieve"}]},
    })
    metadata = _write_headroom_session_fixture(
        tmp_path,
        session_bytes=b"null\n",
        sqlite_rows=[("session-1", sqlite_event, 0)],
    )
    headroom = write_headroom_evidence(output_dir=tmp_path / "headroom", instance_id="case-1", metadata=metadata)
    headroom_ev = json.loads(Path(headroom["openclaw_headroom_evidence_path"]).read_text(encoding="utf-8"))
    assert (headroom_ev["session"]["source"], headroom_ev["session"]["observation_status"]) == ("jsonl", "partial")
    assert headroom_ev["reasons"]["headroom_tool_call_count"] is None

    tokenless = write_tokenless_evidence(
        output_dir=tmp_path / "tokenless", instance_id="case-1", metadata=metadata, raw_output=""
    )
    tokenless_ev = json.loads(Path(tokenless["openclaw_tokenless_evidence_path"]).read_text(encoding="utf-8"))
    assert tokenless_ev["session"]["observation_status"] == "partial"
    assert tokenless_ev["reasons"]["exec_tool_calls"] == 0


def test_headroom_sqlite_fallback_respects_scope_window_and_no_double_counting(tmp_path: Path) -> None:
    hr_event = {"agent_id": "case-1", "instance_id": "case-1", "timestamp_ns": 1500, "message": {"content": [{"type": "toolCall", "name": "headroom_retrieve"}]}}
    wrong_scope = {"agent_id": "other-agent", "instance_id": "case-1", "timestamp_ns": 1500, "message": {"content": [{"type": "toolCall", "name": "headroom_retrieve"}]}}
    outside_window = {"agent_id": "case-1", "instance_id": "case-1", "timestamp_ns": 9000, "message": {"content": [{"type": "toolCall", "name": "headroom_retrieve"}]}}

    # Clean JSONL with 0 headroom calls must NOT be overwritten by SQLite rows.
    clean_line = json.dumps({"message": {"role": "assistant", "content": [{"type": "toolCall", "name": "read"}]}}).encode() + b"\n"
    no_overwrite_meta = _write_headroom_session_fixture(tmp_path / "no-overwrite", session_bytes=clean_line, sqlite_rows=[("session-1", json.dumps(hr_event), 1)])
    ev1 = json.loads(Path(write_headroom_evidence(output_dir=tmp_path / "r1", instance_id="case-1", metadata=no_overwrite_meta)["openclaw_headroom_evidence_path"]).read_text())
    assert (ev1["session"]["source"], ev1["session"]["observation_status"], ev1["reasons"]["headroom_tool_call_count"]) == ("jsonl", "observed", 0)

    # Partial JSONL with 1 headroom call must NOT double-count with SQLite.
    hr_line = json.dumps(hr_event).encode() + b"\n"
    partial_meta = _write_headroom_session_fixture(tmp_path / "partial-no-double", session_bytes=hr_line + b"{bad", sqlite_rows=[("session-1", json.dumps(hr_event), 1)])
    ev2 = json.loads(Path(write_headroom_evidence(output_dir=tmp_path / "r2", instance_id="case-1", metadata=partial_meta)["openclaw_headroom_evidence_path"]).read_text())
    assert (ev2["session"]["source"], ev2["session"]["observation_status"], ev2["reasons"]["headroom_tool_call_count"]) == ("jsonl", "partial", 1)

    # Missing JSONL falls back to SQLite and filters by scope + time window.
    sqlite_meta = _write_headroom_session_fixture(
        tmp_path / "sqlite-window",
        session_bytes=None,
        sqlite_rows=[("session-1", json.dumps(hr_event), 1), ("session-1", json.dumps(wrong_scope), 2), ("session-1", json.dumps(outside_window), 3)],
    )
    sqlite_meta.update({"started_at_ns": "1000", "ended_at_ns": "2000"})
    ev3 = json.loads(Path(write_headroom_evidence(output_dir=tmp_path / "r3", instance_id="case-1", metadata=sqlite_meta)["openclaw_headroom_evidence_path"]).read_text())
    assert (ev3["session"]["source"], ev3["session"]["observation_status"], ev3["reasons"]["headroom_tool_call_count"]) == ("sqlite", "observed", 1)

    # All SQLite rows outside window -> unobservable, not 0.
    sqlite_meta.update({"started_at_ns": "5000", "ended_at_ns": "6000"})
    ev4 = json.loads(Path(write_headroom_evidence(output_dir=tmp_path / "r4", instance_id="case-1", metadata=sqlite_meta)["openclaw_headroom_evidence_path"]).read_text())
    assert (ev4["session"]["source"], ev4["session"]["observation_status"], ev4["reasons"]["headroom_tool_call_count"]) == ("unobservable", "unobservable", None)


@pytest.mark.parametrize(
    ("bounds", "expected_calls"),
    [
        ({}, 7),
        ({"ended_at_ns": "0"}, 3),
        ({"started_at_ns": "0", "ended_at_ns": "0"}, 2),
        ({"ended_at_ns": "0", "ended_at": "1970-01-01T00:00:01Z"}, 3),
        ({"ended_at": "1970-01-01T00:00:00Z"}, 3),
    ],
)
def test_headroom_sqlite_preserves_epoch_window_bounds(
    tmp_path: Path, bounds: dict[str, str], expected_calls: int
) -> None:
    tool_call = {"type": "toolCall", "name": "headroom_retrieve"}
    counts_by_ts = {
        -1: [tool_call],
        0: [tool_call, tool_call],
        1: [tool_call, tool_call, tool_call, tool_call],
    }
    rows = [
        ("session-1", json.dumps({"timestamp_ns": ts, "message": {"content": calls}}), seq)
        for seq, (ts, calls) in enumerate(counts_by_ts.items())
    ]
    metadata = _write_headroom_session_fixture(tmp_path, session_bytes=None, sqlite_rows=rows)
    metadata.update(bounds)
    updates = write_headroom_evidence(output_dir=tmp_path / "run", instance_id="case-1", metadata=metadata)
    evidence = json.loads(Path(updates["openclaw_headroom_evidence_path"]).read_text(encoding="utf-8"))
    assert evidence["session"]["source"] == "sqlite"
    assert evidence["reasons"]["headroom_tool_call_count"] == expected_calls


def test_headroom_replay_uses_recorded_times_for_events_and_bounds(tmp_path: Path) -> None:
    call = {"type": "toolCall", "name": "headroom_retrieve"}
    rows = [
        ("session-1", json.dumps({"timestamp": "now", "created_at": at, "message": {"content": [call]}}), i)
        for i, at in enumerate((1_700_000_000, 1_700_000_001))
    ]
    metadata = _write_headroom_session_fixture(tmp_path, session_bytes=None, sqlite_rows=rows)
    metadata.update({"started_at_ns": "1700000000000000000", "ended_at_ns": " NOW ", "ended_at": "1700000000"})
    updates = write_headroom_evidence(output_dir=tmp_path / "run", instance_id="case-1", metadata=metadata)
    evidence = json.loads(Path(updates["openclaw_headroom_evidence_path"]).read_text(encoding="utf-8"))
    assert evidence["reasons"]["headroom_tool_call_count"] == 1


def test_headroom_matches_numeric_and_string_millisecond_timestamps(tmp_path: Path) -> None:
    call = {"type": "toolCall", "name": "headroom_retrieve"}
    rows = [
        ("session-1", json.dumps({"timestamp": ts, "message": {"content": [call]}}), seq)
        for seq, ts in enumerate((1_700_000_000_000, "1700000000000", 1_700_000_000_001))
    ]
    metadata = _write_headroom_session_fixture(tmp_path, session_bytes=None, sqlite_rows=rows)
    metadata.update({"started_at_ns": "1700000000000000000", "ended_at_ns": "1700000000000000000"})
    updates = write_headroom_evidence(output_dir=tmp_path / "run", instance_id="case-1", metadata=metadata)
    evidence = json.loads(Path(updates["openclaw_headroom_evidence_path"]).read_text(encoding="utf-8"))
    assert evidence["reasons"]["headroom_tool_call_count"] == 2


def test_jsonl_rejects_invalid_utf8_in_json_strings_while_keeping_valid_fffd(tmp_path: Path) -> None:
    mixed = tmp_path / "mixed.jsonl"
    mixed.write_bytes(
        b'{"seq": 1, "ok": "first"}\n'
        b'{"seq": 2, "bad": "mid\xffbyte"}\n'
        b'{"seq": 3, "ok": "third"}\n'
    )
    mixed_res = read_json_lines(mixed)
    assert (mixed_res.status, mixed_res.malformed_lines) == ("partial", 1)
    assert mixed_res.items == ({"seq": 1, "ok": "first"}, {"seq": 3, "ok": "third"})

    all_bad = tmp_path / "all_bad.jsonl"
    all_bad.write_bytes(b'{"bad": "\xfe\xff"}\n')
    bad_res = read_json_lines(all_bad)
    assert (bad_res.status, bad_res.malformed_lines, bad_res.items) == ("partial", 1, ())

    valid_fffd = tmp_path / "valid_fffd.jsonl"
    valid_fffd.write_bytes(
        '{"kind": "literal", "ch": "\ufffd"}\n'.encode("utf-8")
        + b'{"kind": "escape", "ch": "\\ufffd"}\n'
    )
    fffd_res = read_json_lines(valid_fffd)
    assert (fffd_res.status, fffd_res.malformed_lines) == ("clean", 0)
    assert fffd_res.items == (
        {"kind": "literal", "ch": "\ufffd"},
        {"kind": "escape", "ch": "\ufffd"},
    )


def test_writers_report_utf8_corruption_and_valid_fffd_consistently(tmp_path: Path) -> None:
    hr_call = {"type": "toolCall", "name": "headroom_retrieve"}
    valid_line_1 = json.dumps({"seq": 1, "message": {"role": "assistant", "content": [hr_call]}}).encode() + b"\n"
    valid_line_2 = json.dumps({"seq": 2, "message": {"role": "assistant", "content": [hr_call]}}).encode() + b"\n"
    sqlite_event = json.dumps({"message": {"content": [hr_call]}})

    # Mixed valid + invalid UTF-8 + valid: partial, keeps surrounding lines, no SQLite mixing.
    mixed_meta = _write_headroom_session_fixture(
        tmp_path / "mixed",
        session_bytes=valid_line_1 + b'{"text": "bad\xff"}\n' + valid_line_2,
        sqlite_rows=[("session-1", sqlite_event, 0)],
    )
    hr_mixed = json.loads(Path(write_headroom_evidence(output_dir=tmp_path / "hr-mixed", instance_id="case-1", metadata=mixed_meta)["openclaw_headroom_evidence_path"]).read_text())
    assert (hr_mixed["session"]["source"], hr_mixed["session"]["observation_status"]) == ("jsonl", "partial")
    assert (hr_mixed["session"]["line_count"], hr_mixed["reasons"]["headroom_tool_call_count"]) == (2, 2)

    tl_mixed = json.loads(Path(write_tokenless_evidence(output_dir=tmp_path / "tl-mixed", instance_id="case-1", metadata=mixed_meta, raw_output="")["openclaw_tokenless_evidence_path"]).read_text())
    assert (tl_mixed["session"]["observation_status"], tl_mixed["session"]["line_count"], tl_mixed["reasons"]["exec_tool_calls"]) == ("partial", 2, 0)

    # All-bad UTF-8 must NOT report observed/0.
    bad_meta = _write_headroom_session_fixture(
        tmp_path / "all-bad",
        session_bytes=b'{"text": "bad\xff"}\n',
        sqlite_rows=[("session-1", sqlite_event, 0)],
    )
    hr_bad = json.loads(Path(write_headroom_evidence(output_dir=tmp_path / "hr-bad", instance_id="case-1", metadata=bad_meta)["openclaw_headroom_evidence_path"]).read_text())
    assert (hr_bad["session"]["source"], hr_bad["session"]["observation_status"]) == ("jsonl", "partial")
    assert (hr_bad["session"]["line_count"], hr_bad["reasons"]["headroom_tool_call_count"]) == (None, None)

    tl_bad = json.loads(Path(write_tokenless_evidence(output_dir=tmp_path / "tl-bad", instance_id="case-1", metadata=bad_meta, raw_output="")["openclaw_tokenless_evidence_path"]).read_text())
    assert (tl_bad["session"]["observation_status"], tl_bad["session"]["line_count"], tl_bad["reasons"]["exec_tool_calls"]) == ("partial", 0, 0)

    # Valid U+FFFD (literal UTF-8 and JSON escape) + blank file stay observed/0.
    fffd_bytes = '{"message": {"text": "\ufffd"}}\n'.encode("utf-8") + b'{"message": {"text": "\\ufffd"}}\n'
    fffd_meta = _write_headroom_session_fixture(tmp_path / "fffd", session_bytes=fffd_bytes)
    hr_fffd = json.loads(Path(write_headroom_evidence(output_dir=tmp_path / "hr-fffd", instance_id="case-1", metadata=fffd_meta)["openclaw_headroom_evidence_path"]).read_text())
    assert (hr_fffd["session"]["source"], hr_fffd["session"]["observation_status"]) == ("jsonl", "observed")
    assert (hr_fffd["session"]["line_count"], hr_fffd["reasons"]["headroom_tool_call_count"]) == (2, 0)

    tl_fffd = json.loads(Path(write_tokenless_evidence(output_dir=tmp_path / "tl-fffd", instance_id="case-1", metadata=fffd_meta, raw_output="")["openclaw_tokenless_evidence_path"]).read_text())
    assert (tl_fffd["session"]["observation_status"], tl_fffd["session"]["line_count"], tl_fffd["reasons"]["exec_tool_calls"]) == ("observed", 2, 0)


def test_tokenless_preserves_compat_counts_and_tracks_observation_status(tmp_path: Path) -> None:
    profile = tmp_path / "profile"
    sessions = profile / "agents/case-1/sessions"
    sessions.mkdir(parents=True)
    meta = {"agent_id": "case-1", "session_id": "session-1", "openclaw_profile_dir": str(profile)}
    sfile = sessions / "session-1.jsonl"
    sfile.write_text('{"message": {"role": "assistant", "content": [{"type": "toolCall", "name": "exec", "arguments": {"command": "rtk ls"}}]}}\n{"bad', encoding="utf-8")
    partial_tl = json.loads(Path(write_tokenless_evidence(output_dir=tmp_path / "r1", instance_id="case-1", metadata=meta, raw_output="")["openclaw_tokenless_evidence_path"]).read_text())
    assert (partial_tl["session"]["observation_status"], partial_tl["session"]["rtk_command_count"], partial_tl["reasons"]["exec_tool_calls"]) == ("partial", 1, 1)

    sfile.write_text("", encoding="utf-8")
    clean_tl = json.loads(Path(write_tokenless_evidence(output_dir=tmp_path / "r2", instance_id="case-1", metadata=meta, raw_output="")["openclaw_tokenless_evidence_path"]).read_text())
    assert (clean_tl["session"]["observation_status"], clean_tl["session"]["line_count"], clean_tl["reasons"]["exec_tool_calls"]) == ("observed", 0, 0)
