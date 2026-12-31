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

"""Regression tests for BOM and large-integer JSON inputs in OpenClaw evidence readers."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from swe_runner.agents.openclaw.evidence_probes import (
    plugin_config_probe,
    read_json_file,
    read_json_lines,
)
from swe_runner.agents.openclaw.headroom_evidence import _read_sqlite_session_events
from swe_runner.agents.openclaw.headroom_proxy import fetch_proxy_counters, resolve_proxy_url
from swe_runner.agents.openclaw.tokenless_evidence import _extract_exec_command

_HUGE_INTEGER = "9" * 5000


def _start_stats_server(payload: bytes) -> tuple[HTTPServer, str, threading.Thread]:
    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return None

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}", thread


def test_fetch_proxy_counters_accepts_bom_prefixed_stats() -> None:
    payload = b"\xef\xbb\xbf" + json.dumps(
        {
            "requests": {"total": 14},
            "summary": {
                "compression": {
                    "requests_compressed": 11,
                    "total_tokens_removed": 6400,
                    "total_tokens_before_with_cli_filtering": 22000,
                }
            },
        }
    ).encode("utf-8")
    server, base_url, thread = _start_stats_server(payload)
    try:
        snapshot = fetch_proxy_counters(base_url)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert snapshot["reachable"] is True
    assert snapshot["error"] is None
    assert snapshot["requests_total"] == 14
    assert snapshot["requests_compressed"] == 11
    assert snapshot["tokens_removed"] == 6400
    assert snapshot["tokens_before"] == 22000


def test_fetch_proxy_counters_still_rejects_invalid_json() -> None:
    server, base_url, thread = _start_stats_server(b"\xef\xbb\xbfnot-json")
    try:
        snapshot = fetch_proxy_counters(base_url)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert snapshot["reachable"] is False
    assert snapshot["error"] is not None


def test_resolve_proxy_url_tolerates_huge_integer_in_config(tmp_path: Path) -> None:
    config_path = tmp_path / "openclaw.json"
    config_path.write_text(
        '{"plugins": {"entries": {"headroom": {"config": {"proxyUrl": "http://127.0.0.1:8787"}}}}, '
        f'"huge": {_HUGE_INTEGER}}}',
        encoding="utf-8",
    )

    assert resolve_proxy_url(config_path) is None


def test_resolve_proxy_url_still_rejects_malformed_config(tmp_path: Path) -> None:
    config_path = tmp_path / "openclaw.json"
    config_path.write_text('{"plugins": ', encoding="utf-8")

    assert resolve_proxy_url(config_path) is None


def test_evidence_probes_tolerate_huge_integer_in_config(tmp_path: Path) -> None:
    config_path = tmp_path / "openclaw.json"
    config_path.write_text(
        '{"plugins": {"entries": {"headroom": {"enabled": true}}, "slots": {"contextEngine": "headroom"}}, '
        f'"huge": {_HUGE_INTEGER}}}',
        encoding="utf-8",
    )

    file_result = read_json_file(config_path)
    assert file_result["exists"] is True
    assert file_result["content"] is None

    config_result = plugin_config_probe(config_path, "headroom")
    assert config_result["exists"] is True
    assert config_result["entry_enabled"] is None
    assert config_result["context_engine_slot"] is None


def test_evidence_probes_still_read_normal_config(tmp_path: Path) -> None:
    config_path = tmp_path / "openclaw.json"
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

    file_result = read_json_file(config_path)
    assert file_result["exists"] is True
    assert isinstance(file_result["content"], dict)

    config_result = plugin_config_probe(config_path, "headroom")
    assert config_result["entry_enabled"] is True
    assert config_result["context_engine_slot"] == "headroom"


def test_read_json_lines_accepts_bom_on_later_lines(tmp_path: Path) -> None:
    jsonl_path = tmp_path / "session.jsonl"
    jsonl_path.write_bytes(
        b'\xef\xbb\xbf{"type": "event", "seq": 1}\n'
        b'\xef\xbb\xbf{"type": "event", "seq": 2}\n'
    )

    result = read_json_lines(jsonl_path)

    assert result.status == "clean"
    assert result.malformed_lines == 0
    assert [item["seq"] for item in result.items] == [1, 2]


def test_read_json_lines_still_rejects_bom_inside_a_line(tmp_path: Path) -> None:
    jsonl_path = tmp_path / "session.jsonl"
    jsonl_path.write_bytes(b'{"type": "event", \xef\xbb\xbf"seq": 1}\n')

    result = read_json_lines(jsonl_path)

    assert result.status == "partial"
    assert result.malformed_lines == 1
    assert result.items == ()


def test_read_sqlite_session_events_accepts_bom_prefixed_event_json(tmp_path: Path) -> None:
    store = tmp_path / "agent.sqlite"
    event = {"session_id": "s1", "message": {"content": [{"type": "toolCall", "name": "headroom_retrieve"}]}}
    encoded = json.dumps(event).encode("utf-8")
    with closing(sqlite3.connect(store)) as connection, connection:
        connection.execute("CREATE TABLE transcript_events (session_id TEXT, event_json BLOB, seq INTEGER)")
        connection.execute(
            "INSERT INTO transcript_events VALUES (?, ?, 1)",
            ("s1", b"\xef\xbb\xbf" + encoded),
        )
        connection.execute(
            "INSERT INTO transcript_events VALUES (?, ?, 2)",
            ("s1", "\ufeff" + json.dumps(event)),
        )

    result = _read_sqlite_session_events(
        store,
        session_id="s1",
        agent_id=None,
        instance_id=None,
        window_start_ns=None,
        window_end_ns=None,
    )

    assert result is not None
    items, partial = result
    assert partial is False
    assert len(items) == 2


def test_read_sqlite_session_events_still_reports_malformed_event_json(tmp_path: Path) -> None:
    store = tmp_path / "agent.sqlite"
    with closing(sqlite3.connect(store)) as connection, connection:
        connection.execute("CREATE TABLE transcript_events (session_id TEXT, event_json BLOB, seq INTEGER)")
        connection.execute("INSERT INTO transcript_events VALUES (?, ?, 1)", ("s1", b"{bad"))

    result = _read_sqlite_session_events(
        store,
        session_id="s1",
        agent_id=None,
        instance_id=None,
        window_start_ns=None,
        window_end_ns=None,
    )

    assert result == ([], True)


def test_extract_exec_command_accepts_bom_prefixed_arguments() -> None:
    assert _extract_exec_command('\ufeff{"command": "rtk git status"}') == "rtk git status"


def test_extract_exec_command_still_rejects_non_json_arguments() -> None:
    assert _extract_exec_command("not-json") is None
