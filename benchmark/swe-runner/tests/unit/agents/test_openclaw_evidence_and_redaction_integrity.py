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

"""Offline regression tests for OpenClaw evidence probes, headroom stats, and manifest redaction."""

from __future__ import annotations

import json
import sqlite3
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest

from swe_runner.agents.openclaw import evidence_probes, headroom_evidence, headroom_proxy
from swe_runner.run.io import manifest_records


class _FakeResponse:
    def __init__(self, body: bytes, status: int = 200) -> None:
        self._body = body
        self.status = status

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def read(self) -> bytes:
        return self._body


def test_evidence_probes_accept_utf8_bom_json_and_jsonl(tmp_path: Path) -> None:
    json_path = tmp_path / "probe.json"
    json_path.write_bytes(b'\xef\xbb\xbf{"ok": true}')
    read_result = evidence_probes.read_json_file(json_path)
    assert read_result["exists"] is True
    assert read_result["content"] == {"ok": True}

    config_path = tmp_path / "openclaw.json"
    config_path.write_bytes(
        b'\xef\xbb\xbf'
        + json.dumps(
            {
                "plugins": {
                    "entries": {"headroom": {"enabled": True}},
                    "allow": ["headroom"],
                    "slots": {"contextEngine": "headroom"},
                }
            }
        ).encode("utf-8")
    )
    cfg = evidence_probes.plugin_config_probe(config_path, "headroom")
    assert cfg["entry_enabled"] is True
    assert cfg["allow_present"] is True
    assert cfg["allow_contains_plugin"] is True
    assert cfg["context_engine_slot"] == "headroom"

    jsonl_path = tmp_path / "session.jsonl"
    jsonl_path.write_bytes(b'\xef\xbb\xbf{"type": "event", "seq": 1}\n{"type": "event", "seq": 2}\n')
    lines_result = evidence_probes.read_json_lines(jsonl_path)
    assert lines_result.status == "clean"
    assert lines_result.malformed_lines == 0
    assert len(lines_result.items) == 2

    bom_blank_path = tmp_path / "bom_blank.jsonl"
    bom_blank_path.write_bytes(b'\xef\xbb\xbf\n{"type": "event", "seq": 1}\n')
    blank_result = evidence_probes.read_json_lines(bom_blank_path)
    assert blank_result.status == "clean"
    assert blank_result.malformed_lines == 0
    assert len(blank_result.items) == 1


def test_bom_prefixed_trajectory_and_proxy_url_config(tmp_path: Path) -> None:
    traj_path = tmp_path / "traj.jsonl"
    record = {
        "type": "trace.metadata",
        "data": {
            "plugins": {
                "importedRuntimePluginIds": ["headroom"],
                "entries": [{"id": "headroom", "status": "loaded", "activated": True, "explicitlyEnabled": False}],
            }
        },
    }
    traj_path.write_bytes(b"\xef\xbb\xbf" + json.dumps(record).encode("utf-8") + b"\n")
    summary = evidence_probes.plugin_trajectory_probe(traj_path, "headroom")
    assert summary["imported"] is True
    assert summary["status"] == "loaded"
    assert summary["activated"] is True
    assert summary["explicitly_enabled"] is False

    cfg_path = tmp_path / "openclaw-proxy.json"
    cfg_payload = {"plugins": {"entries": {"headroom": {"config": {"proxyUrl": "http://127.0.0.1:8787"}}}}}
    cfg_path.write_bytes(b"\xef\xbb\xbf" + json.dumps(cfg_payload).encode("utf-8"))
    assert headroom_proxy.resolve_proxy_url(cfg_path) == "http://127.0.0.1:8787"


def test_parse_time_ns_handles_scientific_and_huge_decimals() -> None:
    assert headroom_evidence._parse_time_ns("1.765e+09") == 1_765_000_000_000_000_000
    assert headroom_evidence._parse_time_ns("1e+09") == 1_000_000_000_000_000_000
    assert headroom_evidence._decimal_to_ns(Decimal("1e5000"), assume_ns=False) is None
    assert headroom_evidence._decimal_to_ns(Decimal("1e5000"), assume_ns=True) is None
    assert headroom_evidence._parse_time_ns("1e5000") is None
    assert headroom_evidence._decimal_to_ns(Decimal("0.5"), assume_ns=False) == 500_000_000


def test_sqlite_session_events_reject_falsy_bad_ids_and_fall_through_bad_ts(tmp_path: Path) -> None:
    store = tmp_path / "agent.sqlite"
    with sqlite3.connect(store) as conn:
        conn.execute(
            "CREATE TABLE transcript_events (id INTEGER PRIMARY KEY, session_id TEXT, created_at_ns TEXT, created_at TEXT, event_json TEXT)"
        )
        rows = [
            (1, "s1", "1764547205000000000", "2026-12-01T00:00:05Z", json.dumps({"session_id": False})),
            (2, "s1", "1764547205000000000", "2026-12-01T00:00:05Z", json.dumps({"agent_id": 0})),
            (3, "s1", "1764547205000000000", "2026-12-01T00:00:05Z", json.dumps({"instance_id": []})),
            (4, "s1", "bad", "2026-12-01T00:00:05Z", json.dumps({"session_id": "s1", "agent_id": "a1", "instance_id": "i1", "ok": True})),
        ]
        conn.executemany("INSERT INTO transcript_events VALUES (?, ?, ?, ?, ?)", rows)
        conn.commit()

    start_ns = headroom_evidence._parse_time_ns("2026-12-01T00:00:00Z")
    end_ns = headroom_evidence._parse_time_ns("2026-12-01T00:01:00Z")
    result = headroom_evidence._read_sqlite_session_events(
        store,
        session_id="s1",
        agent_id="a1",
        instance_id="i1",
        window_start_ns=start_ns,
        window_end_ns=end_ns,
    )
    assert result is not None
    items, partial = result
    assert partial is False
    assert len(items) == 1
    assert items[0]["ok"] is True


def test_headroom_proxy_rejects_port_zero_and_non_dict_stats() -> None:
    normalized, error = headroom_proxy._validate_http_proxy_url("http://127.0.0.1:0")
    assert normalized is None
    assert error is not None

    with patch("urllib.request.build_opener") as mock_opener:
        mock_opener.return_value.open.return_value = _FakeResponse(b'["not-a-dict"]')
        snapshot = headroom_proxy.fetch_proxy_counters("http://127.0.0.1:8787")
    assert snapshot["reachable"] is False
    assert snapshot["error"] is not None
    assert "dict" in str(snapshot["error"]) or "object" in str(snapshot["error"])


@pytest.mark.parametrize(
    ("before", "after", "exp_traffic", "exp_comp"),
    [
        (
            {"reachable": "false", "requests_total": 1, "requests_compressed": 0, "tokens_removed": 0, "tokens_before": 0},
            {"reachable": True, "requests_total": 2, "requests_compressed": 1, "tokens_removed": 10, "tokens_before": 20},
            False,
            False,
        ),
        (
            {"reachable": True, "requests_total": -5, "requests_compressed": 0, "tokens_removed": 0, "tokens_before": 0},
            {"reachable": True, "requests_total": 5, "requests_compressed": 2, "tokens_removed": 10, "tokens_before": 20},
            False,
            False,
        ),
        (
            {"reachable": True, "requests_total": 1, "requests_compressed": 0, "tokens_removed": 0, "tokens_before": 0},
            {"reachable": True, "requests_total": 4, "requests_compressed": 2, "tokens_removed": 50, "tokens_before": 100},
            True,
            True,
        ),
    ],
)
def test_proxy_compression_delta_requires_bool_reachable_and_non_negative_counters(
    before: dict[str, object],
    after: dict[str, object],
    exp_traffic: bool,
    exp_comp: bool,
) -> None:
    delta = headroom_proxy.proxy_compression_delta(before, after)
    assert delta["traffic_observed"] is exp_traffic
    assert delta["compression_observed"] is exp_comp


def test_manifest_redaction_covers_plural_and_header_credentials_but_keeps_token_limits() -> None:
    payload = {
        "openai_api_keys": ["sk-a"],
        "apiKeys": ["sk-b"],
        "db_passwords": ["pw"],
        "client_secrets": ["sec"],
        "session_cookie": "sid=1",
        "request_cookies": "a=b",
        "proxy_authorization": "Basic xyz",
        "service_credentials": {"u": "p"},
        "access_tokens": ["t1"],
        "refresh_tokens": ["t2"],
        "auth_tokens": ["t3"],
        "bearer_tokens": ["t4"],
        "max_tokens": 4096,
        "prompt_tokens": 512,
        "completion_tokens": 256,
        "total_tokens": 768,
    }
    redacted = manifest_records._redact_sensitive(payload)
    for secret_key in (
        "openai_api_keys",
        "apiKeys",
        "db_passwords",
        "client_secrets",
        "session_cookie",
        "request_cookies",
        "proxy_authorization",
        "service_credentials",
        "access_tokens",
        "refresh_tokens",
        "auth_tokens",
        "bearer_tokens",
    ):
        assert redacted[secret_key] == "<redacted>", secret_key
    assert redacted["max_tokens"] == 4096
    assert redacted["prompt_tokens"] == 512
    assert redacted["completion_tokens"] == 256
    assert redacted["total_tokens"] == 768
