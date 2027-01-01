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
"""Reject duplicate JSON keys in OpenClaw evidence and configuration inputs."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest

from swe_runner.agents.openclaw import (
    config,
    evidence_probes,
    headroom_proxy,
    sandbox,
    tokenless_evidence,
)
from swe_runner.common.dataset_json import JSONInputError, loads_unique_json


class _Response:
    status = 200

    def __init__(self, payload: str) -> None:
        self.payload = payload

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *args: object) -> bool:
        return False

    def read(self) -> bytes:
        return self.payload.encode("utf-8")


def test_loads_unique_json_rejects_duplicate_keys_at_any_depth() -> None:
    for raw in ('{"a":1,"a":2}', '{"outer":[{"a":1,"\\u0061":2}]}'):
        with pytest.raises(JSONInputError, match="Duplicate JSON key"):
            loads_unique_json(raw, source="fixture")
    assert loads_unique_json('{"a":1}', source="fixture") == {"a": 1}


def test_loads_unique_json_propagates_decoder_recursion_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_loads(*args: object, **kwargs: object) -> object:
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr("swe_runner.common.dataset_json.json.loads", fail_loads)
    with pytest.raises(RecursionError):
        loads_unique_json("{}", source="fixture")


def test_evidence_probes_reject_duplicate_json(tmp_path: Path) -> None:
    duplicate = tmp_path / "dup.json"
    duplicate.write_text('{"plugins":{"entries":{"tokenless":{"enabled":false,"enabled":true}}}}', encoding="utf-8")
    assert evidence_probes.read_json_file(duplicate)["content"] is None
    assert evidence_probes.plugin_config_probe(duplicate, "tokenless")["entry_enabled"] is None

    lines = tmp_path / "dup.jsonl"
    lines.write_text('{"a":1,"a":2}\n{"ok":true}\n', encoding="utf-8")
    result = evidence_probes.read_json_lines(lines)
    assert result.items == ({"ok": True},)
    assert result.malformed_lines == 1


def test_evidence_probes_accept_valid_json(tmp_path: Path) -> None:
    config = tmp_path / "openclaw.json"
    config.write_text('{"plugins":{"entries":{"tokenless":{"enabled":true}}}}', encoding="utf-8")
    assert evidence_probes.read_json_file(config)["content"]["plugins"]["entries"]["tokenless"]["enabled"] is True
    assert evidence_probes.plugin_config_probe(config, "tokenless")["entry_enabled"] is True


def test_load_openclaw_config_rejects_duplicate_json5_keys(tmp_path: Path) -> None:
    cfg = tmp_path / "openclaw.json"
    cfg.write_text("// comment\n{plugins: {entries: {tokenless: {enabled: false, enabled: true}}}}", encoding="utf-8")
    with pytest.raises(RuntimeError, match="Duplicate key"):
        config.load_openclaw_config(cfg)
    cfg.write_text("// comment\n{plugins: {entries: {tokenless: {enabled: true}}}}", encoding="utf-8")
    assert config.load_openclaw_config(cfg)["plugins"]["entries"]["tokenless"]["enabled"] is True


def test_headroom_proxy_rejects_duplicate_config_and_stats(tmp_path: Path) -> None:
    config = tmp_path / "openclaw.json"
    config.write_text(
        '{"plugins":{"entries":{"headroom":{"config":{"proxyUrl":"http://127.0.0.1:1"},'
        '"config":{"proxyUrl":"http://127.0.0.1:2"}}}}}',
        encoding="utf-8",
    )
    assert headroom_proxy.resolve_proxy_url(config) is None

    with patch.object(
        headroom_proxy.urllib.request,
        "urlopen",
        return_value=_Response('{"requests":{"total":1,"total":2}}'),
    ):
        snapshot = headroom_proxy.fetch_proxy_counters("http://fixture.invalid")
    assert snapshot["reachable"] is False
    assert "Duplicate JSON key" in str(snapshot["error"])


def test_headroom_proxy_accepts_valid_config_and_stats(tmp_path: Path) -> None:
    config = tmp_path / "openclaw.json"
    config.write_text(
        '{"plugins":{"entries":{"headroom":{"config":{"proxyUrl":"http://127.0.0.1:8803"}}}}}',
        encoding="utf-8",
    )
    assert headroom_proxy.resolve_proxy_url(config) == "http://127.0.0.1:8803"

    payload = (
        '{"requests":{"total":4},"summary":{"compression":{'
        '"requests_compressed":2,"total_tokens_removed":8,'
        '"total_tokens_before_with_cli_filtering":16}}}'
    )
    with patch.object(headroom_proxy.urllib.request, "urlopen", return_value=_Response(payload)):
        snapshot = headroom_proxy.fetch_proxy_counters("http://fixture.invalid")
    assert snapshot["reachable"] is True
    assert snapshot["requests_total"] == 4
    assert snapshot["requests_compressed"] == 2


def test_sandbox_rejects_duplicate_manifest_and_explain_json(tmp_path: Path) -> None:
    manifest = tmp_path / "openclaw.plugin.json"
    manifest.write_text('{"id":"tokenless","id":"other"}', encoding="utf-8")
    assert sandbox._read_plugin_manifest_id(manifest) is None
    manifest.write_text("// comment\n{id:'tokenless', id:'other'}", encoding="utf-8")
    assert sandbox._read_plugin_manifest_id(manifest) is None

    with pytest.raises(RuntimeError, match="invalid JSON"):
        sandbox._extract_sandbox_explain_json('{"sandbox":{"mode":"on","mode":"off"}}', agent_id="case")
    with pytest.raises(RuntimeError, match="invalid JSON"):
        sandbox._extract_sandbox_explain_json(
            '[tokenless] log\n{"sandbox":{"mode":"on","mode":"off"}}', agent_id="case"
        )


def test_sandbox_accepts_valid_manifest_and_explain_json(tmp_path: Path) -> None:
    manifest = tmp_path / "openclaw.plugin.json"
    manifest.write_text('{"id":"tokenless"}', encoding="utf-8")
    assert sandbox._read_plugin_manifest_id(manifest) == "tokenless"
    manifest.write_text("// comment\n{id:'tokenless'}", encoding="utf-8")
    assert sandbox._read_plugin_manifest_id(manifest) == "tokenless"
    assert sandbox._extract_sandbox_explain_json('{"sandbox":{"mode":"on"}}', agent_id="case") == {
        "sandbox": {"mode": "on"}
    }
    assert sandbox._extract_sandbox_explain_json(
        '[tokenless] log\n{"sandbox":{"mode":"on"}}', agent_id="case"
    ) == {"sandbox": {"mode": "on"}}


def test_tokenless_evidence_rejects_duplicate_arguments_and_events(tmp_path: Path) -> None:
    assert tokenless_evidence._extract_exec_command('{"command":"ls","command":"pwd"}') is None
    assert tokenless_evidence._extract_exec_command('{"command":"rtk git status"}') == "rtk git status"

    store = tmp_path / "events.sqlite"
    with closing(sqlite3.connect(store)) as connection, connection:
        connection.execute("CREATE TABLE transcript_events (session_id TEXT, event_json BLOB, seq INTEGER)")
        connection.executemany(
            "INSERT INTO transcript_events VALUES (?, ?, ?)",
            [
                ("session-1", '{"command":"ls","command":"pwd"}', 1),
            ],
        )
    assert tokenless_evidence._read_sqlite_session_events(store, session_id="session-1") == ([], True)

    with closing(sqlite3.connect(store)) as connection, connection:
        connection.execute("DELETE FROM transcript_events")
        connection.execute(
            "INSERT INTO transcript_events VALUES (?, ?, ?)",
            ("session-1", json.dumps({"message": {"role": "assistant"}}), 1),
        )
    result = tokenless_evidence._read_sqlite_session_events(store, session_id="session-1")
    assert result == ([{"message": {"role": "assistant"}}], False)
