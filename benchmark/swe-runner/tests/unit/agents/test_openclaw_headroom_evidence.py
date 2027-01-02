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

"""Tests for OpenClaw Headroom evidence collection."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest

from swe_runner.agents.openclaw.headroom_evidence import (
    _matches_optional_id,
    _summarize_session_jsonl,
    write_headroom_evidence,
)
from swe_runner.agents.openclaw.headroom_proxy import (
    _is_loopback_host,
    fetch_proxy_counters,
    proxy_compression_delta,
    resolve_proxy_url,
)


def _counters(*, total: int, compressed: int, reachable: bool = True) -> dict[str, object]:
    return {
        "proxy_url": "http://127.0.0.1:8801",
        "reachable": reachable,
        "error": None,
        "requests_total": total,
        "requests_compressed": compressed,
        "tokens_removed": 0,
        "tokens_before": 0,
    }


def _compressing_delta() -> dict[str, object]:
    """A delta showing traffic that actually got compressed."""
    return proxy_compression_delta(_counters(total=0, compressed=0), _counters(total=29, compressed=22))


def _prepare_profile(tmp_path: Path, *, context_engine: str | None) -> dict[str, str]:
    """Build a profile that satisfies every activation precondition except the slot."""
    profile_dir = tmp_path / "profile"
    sessions_dir = profile_dir / "agents" / "case-1" / "sessions"
    sessions_dir.mkdir(parents=True)

    extension_dir = profile_dir / "extensions" / "headroom"
    extension_dir.mkdir(parents=True)
    (extension_dir / "openclaw.plugin.json").write_text('{"id":"headroom"}', encoding="utf-8")

    plugins: dict[str, object] = {"entries": {"headroom": {"enabled": True}}}
    if context_engine is not None:
        plugins["slots"] = {"contextEngine": context_engine}
    config_path = profile_dir / "openclaw.json"
    config_path.write_text(json.dumps({"plugins": plugins}), encoding="utf-8")

    (sessions_dir / "session-1.trajectory.jsonl").write_text(
        json.dumps(
            {
                "type": "trace.metadata",
                "data": {
                    "plugins": {
                        "importedRuntimePluginIds": ["headroom"],
                        "entries": [{"id": "headroom", "status": "loaded", "activated": True}],
                    }
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (sessions_dir / "session-1.jsonl").write_text(
        json.dumps(
            {
                "message": {
                    "role": "assistant",
                    "content": [{"type": "toolCall", "name": "headroom_retrieve", "arguments": {}}],
                }
            }
        )
        + "\n",
        encoding="utf-8",
    )

    return {
        "agent_id": "case-1",
        "session_id": "session-1",
        "openclaw_profile_dir": str(profile_dir),
        "openclaw_config_path": str(config_path),
    }


def test_write_headroom_evidence_records_weak_evidence_when_files_are_missing(tmp_path: Path) -> None:
    metadata = {
        "agent_id": "case-1",
        "session_id": "session-1",
        "openclaw_profile_dir": str(tmp_path / "missing-profile"),
        "openclaw_config_path": str(tmp_path / "missing-config.json"),
    }

    updates = write_headroom_evidence(
        output_dir=tmp_path / "run",
        instance_id="django/django#13448",
        metadata=metadata,
    )

    assert updates["openclaw_headroom_evidence_strong"] == "false"
    assert updates["openclaw_headroom_context_engine_active"] == "false"
    # No trajectory file means the probe never ran; reporting "false" here would
    # read as a load failure that was never observed.
    assert updates["openclaw_headroom_plugin_loaded"] == "unobservable"

    evidence_path = Path(updates["openclaw_headroom_evidence_path"])
    assert evidence_path.name == "django-django-13448.json"
    evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    assert evidence["strong"] is False
    assert evidence["reasons"] == {
        "config_enabled": False,
        "context_engine_active": False,
        "profile_extension_present": False,
        "plugin_loaded": None,
        "proxy_traffic_observed": False,
        "proxy_compression_observed": False,
        "headroom_tool_call_count": None,
    }


def test_write_headroom_evidence_records_strong_evidence_when_the_proxy_compressed(
    tmp_path: Path,
) -> None:
    metadata = _prepare_profile(tmp_path, context_engine="headroom")

    updates = write_headroom_evidence(
        output_dir=tmp_path / "run",
        instance_id="case-1",
        metadata=metadata,
        proxy_delta=_compressing_delta(),
    )

    assert updates["openclaw_headroom_evidence_strong"] == "true"
    assert updates["openclaw_headroom_plugin_loaded"] == "true"
    assert updates["openclaw_headroom_context_engine_active"] == "true"
    assert updates["openclaw_headroom_proxy_compression_observed"] == "true"

    evidence = json.loads(Path(updates["openclaw_headroom_evidence_path"]).read_text(encoding="utf-8"))
    assert evidence["reasons"]["headroom_tool_call_count"] == 1
    assert evidence["proxy"]["requests_compressed"] == 22


def test_write_headroom_evidence_is_weak_when_a_fully_configured_arm_sent_no_proxy_traffic(
    tmp_path: Path,
) -> None:
    """The failure that made three arm-C attempts look like plain baseline runs.

    Every agent-side precondition holds, so any config-only check passes, yet no
    request reached the proxy and the arm measured nothing but the baseline.
    """
    metadata = _prepare_profile(tmp_path, context_engine="headroom")

    updates = write_headroom_evidence(
        output_dir=tmp_path / "run",
        instance_id="case-1",
        metadata=metadata,
        proxy_delta=proxy_compression_delta(_counters(total=0, compressed=0), _counters(total=0, compressed=0)),
    )

    assert updates["openclaw_headroom_evidence_strong"] == "false"
    assert updates["openclaw_headroom_proxy_traffic_observed"] == "false"


def test_write_headroom_evidence_is_weak_when_traffic_arrived_uncompressed(tmp_path: Path) -> None:
    """Routing working is not compression working; the two must stay separable."""
    metadata = _prepare_profile(tmp_path, context_engine="headroom")

    updates = write_headroom_evidence(
        output_dir=tmp_path / "run",
        instance_id="case-1",
        metadata=metadata,
        proxy_delta=proxy_compression_delta(_counters(total=0, compressed=0), _counters(total=29, compressed=0)),
    )

    assert updates["openclaw_headroom_proxy_traffic_observed"] == "true"
    assert updates["openclaw_headroom_proxy_compression_observed"] == "false"
    assert updates["openclaw_headroom_evidence_strong"] == "false"


def test_write_headroom_evidence_is_weak_when_plugin_is_enabled_without_the_slot(tmp_path: Path) -> None:
    """An enabled plugin that does not hold the exclusive slot is inert, not active."""
    metadata = _prepare_profile(tmp_path, context_engine=None)

    updates = write_headroom_evidence(
        output_dir=tmp_path / "run",
        instance_id="case-1",
        metadata=metadata,
        proxy_delta=_compressing_delta(),
    )

    assert updates["openclaw_headroom_context_engine_active"] == "false"
    assert updates["openclaw_headroom_evidence_strong"] == "false"
    # The plugin did load; only the slot claim is missing, and that alone must void the arm.
    assert updates["openclaw_headroom_plugin_loaded"] == "true"


def test_proxy_counter_delta_rejects_a_counter_reset() -> None:
    """A restarted proxy zeroes its counters; a negative delta proves nothing."""
    delta = proxy_compression_delta(_counters(total=30, compressed=22), _counters(total=2, compressed=1))

    assert delta["requests_total"] == -28
    assert delta["traffic_observed"] is False
    assert delta["compression_observed"] is False


def test_proxy_counter_delta_is_empty_when_the_proxy_is_unreachable() -> None:
    delta = proxy_compression_delta(
        _counters(total=0, compressed=0, reachable=False),
        _counters(total=29, compressed=22),
    )

    assert delta["traffic_observed"] is False
    assert delta["requests_total"] is None


def test_resolve_proxy_url_reads_the_plugin_entry(tmp_path: Path) -> None:
    config_path = tmp_path / "openclaw.json"
    config_path.write_text(
        json.dumps(
            {
                "plugins": {
                    "entries": {
                        "headroom": {
                            "enabled": True,
                            "config": {"proxyUrl": "http://127.0.0.1:8803/"},
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    assert resolve_proxy_url(config_path) == "http://127.0.0.1:8803"
    assert resolve_proxy_url(tmp_path / "absent.json") is None


@pytest.mark.parametrize("traffic_observed", [True, False])
def test_parallel_proxy_counts_are_not_instance_evidence(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, traffic_observed: bool
) -> None:
    metadata = _prepare_profile(tmp_path, context_engine="headroom")
    delta = _compressing_delta() if traffic_observed else {"traffic_observed": False}
    updates = write_headroom_evidence(
        output_dir=tmp_path / "run",
        instance_id="case-1",
        metadata=metadata,
        proxy_delta=delta,
        workers=4,
    )
    evidence = json.loads(Path(updates["openclaw_headroom_evidence_path"]).read_text())
    assert updates["openclaw_headroom_evidence_strong"] == "false"
    assert updates["openclaw_headroom_proxy_traffic_observed"] == "false"
    assert evidence["proxy"]["attribution_scope"] == "arm"
    assert evidence["proxy"]["traffic_observed"] is traffic_observed
    assert ("OPENCLAW_HEADROOM_NO_PROXY_TRAFFIC" in caplog.text) is not traffic_observed


def test_headroom_recovery_count_uses_the_requested_store_and_session(tmp_path: Path) -> None:
    metadata = _prepare_profile(tmp_path / "run%20A", context_engine="headroom")
    profile = Path(metadata["openclaw_profile_dir"])
    (profile / "agents" / "case-1" / "sessions" / "session-1.jsonl").unlink()
    store = profile / "agents" / "case-1" / "agent" / "openclaw-agent.sqlite"
    neighbor = tmp_path / "run A" / store.relative_to(tmp_path / "run%20A")
    for path, tool_name in ((store, "headroom_retrieve"), (neighbor, "read")):
        path.parent.mkdir(parents=True)
        event = json.dumps({"message": {"content": [{"type": "toolCall", "name": tool_name}]}})
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute("CREATE TABLE transcript_events (session_id TEXT, event_json TEXT, seq INTEGER)")
            connection.execute("INSERT INTO transcript_events VALUES ('session-1', ?, 1)", (event,))
            connection.execute("INSERT INTO transcript_events VALUES ('other-session', ?, 2)", (event,))
    updates = write_headroom_evidence(output_dir=tmp_path / "run", instance_id="case-1", metadata=metadata)
    evidence = json.loads(Path(updates["openclaw_headroom_evidence_path"]).read_text())
    assert evidence["reasons"]["headroom_tool_call_count"] == 1
    assert evidence["session"]["source"] == "sqlite"


class _FakeStatsResponse:
    def __init__(self, body: bytes) -> None:
        self._body = body
        self.status = 200

    def __enter__(self) -> _FakeStatsResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def read(self) -> bytes:
        return self._body


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("localhost", True),
        ("localhost.", True),
        ("LOCALHOST.", True),
        ("localhost..", False),
        ("127.0.0.1", True),
        ("127.0.0.1.", False),
        ("::1", True),
        ("::1%lo", True),
        ("::ffff:127.0.0.1", True),
        ("::ffff:7f00:1", True),
        ("::ffff:192.0.2.1", False),
        ("0.0.0.0", False),
        ("example.com", False),
    ],
)
def test_is_loopback_host_handles_fqdn_trailing_dot_and_ipv4_mapped_ipv6(host: str, expected: bool) -> None:
    assert _is_loopback_host(host) is expected


@pytest.mark.parametrize(
    ("proxy_url", "expect_bypass"),
    [
        ("http://localhost.:8787", True),
        ("http://LOCALHOST.:8787", True),
        ("http://[::ffff:127.0.0.1]:8787", True),
        ("http://[::1]:8787", True),
        ("http://127.0.0.1:8787", True),
        ("http://localhost..:8787", False),
        ("http://example.com:8787", False),
    ],
)
def test_fetch_proxy_counters_bypasses_ambient_proxy_only_for_valid_loopback_hosts(
    monkeypatch: pytest.MonkeyPatch,
    proxy_url: str,
    expect_bypass: bool,
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    body = b'{"requests": {"total": 7}, "summary": {"compression": {"requests_compressed": 3}}}'

    mock_urlopen = _FakeStatsResponse(body)
    with (
        patch("swe_runner.agents.openclaw.headroom_proxy.urllib.request.build_opener") as mock_build_opener,
        patch(
            "swe_runner.agents.openclaw.headroom_proxy.urllib.request.urlopen",
            return_value=mock_urlopen,
        ) as patched_urlopen,
        patch("swe_runner.agents.openclaw.headroom_proxy._STDLIB_URLOPEN", new=patched_urlopen),
    ):
        mock_build_opener.return_value.open.return_value = _FakeStatsResponse(body)
        snapshot = fetch_proxy_counters(proxy_url)

    assert snapshot["reachable"] is True
    assert snapshot["requests_total"] == 7
    if expect_bypass:
        mock_build_opener.assert_called_once()
        patched_urlopen.assert_not_called()
    else:
        mock_build_opener.assert_not_called()
        patched_urlopen.assert_called_once()


@pytest.mark.parametrize(
    ("before_url", "after_url", "should_match"),
    [
        ("http://127.0.0.1:8787", "http://127.0.0.1:9999", False),
        ("http://127.0.0.1:8787", "http://127.0.0.2:8787", False),
        ("http://127.0.0.1:8787", "https://127.0.0.1:8787", False),
        ("http://127.0.0.1:8787/a", "http://127.0.0.1:8787/b", False),
        ("http://127.0.0.1:8787", "http://localhost:8787", False),
        ("http://127.0.0.1:8787", None, False),
        (None, None, False),
        ("http://127.0.0.1:8787", "", False),
        ("http://127.0.0.1:8787", 123, False),
        ("http://localhost..:8787", "http://localhost..:8787", False),
        ("http://127.0.0.1:8787", "http://127.0.0.1.:8787", False),
        ("http://127.0.0.1.:8787", "http://127.0.0.1.:8787", False),
        ("http://127.0.0.1:8787?", "http://127.0.0.1:8787", False),
        ("http://127.0.0.1:8787#", "http://127.0.0.1:8787", False),
        ("http://127.0.0.1:8787?/", "http://127.0.0.1:8787", False),
        ("http://127.0.0.1:8787#/", "http://127.0.0.1:8787", False),
        ("http://[::1%25LO]:8787", "http://[::1%25lo]:8787", False),
        ("http://proxy.internal:8787", "http://proxy.internal.:8787", False),
        ("http://headroom:8787", "http://headroom.:8787", False),
        ("http://proxy.internal..:8787", "http://proxy.internal..:8787", False),
        ("HTTP://PROXY.INTERNAL.:8787/", "http://proxy.internal.:8787", True),
        ("HTTP://PROXY.INTERNAL:8787/", "http://proxy.internal:8787", True),
        ("HTTP://LOCALHOST.:8787/", "http://localhost:8787", True),
        ("http://127.0.0.1", "http://127.0.0.1:80/", True),
        ("https://localhost:443/", "https://LOCALHOST.", True),
        ("http://127.0.0.1:8787/api/", "http://127.0.0.1:8787/api", True),
        ("http://[0:0:0:0:0:0:0:1]:8787", "http://[::1]:8787", True),
    ],
)
def test_proxy_compression_delta_normalizes_and_scopes_proxy_urls(
    before_url: object,
    after_url: object,
    should_match: bool,
) -> None:
    before = {**_counters(total=1, compressed=0), "proxy_url": before_url}
    after = {**_counters(total=10, compressed=5), "proxy_url": after_url}

    delta = proxy_compression_delta(before, after)

    if should_match:
        assert delta["requests_total"] == 9
        assert delta["requests_compressed"] == 5
        assert delta["traffic_observed"] is True
        assert delta["compression_observed"] is True
    else:
        assert delta["requests_total"] is None
        assert delta["requests_compressed"] is None
        assert delta["tokens_removed"] is None
        assert delta["tokens_before"] is None
        assert delta["traffic_observed"] is False
        assert delta["compression_observed"] is False


def test_proxy_compression_delta_rejects_one_sided_proxy_url_or_none() -> None:
    omitted = _counters(total=1, compressed=0)
    omitted_after = _counters(total=6, compressed=3)
    for before, after in (
        ({**omitted, "proxy_url": None}, omitted_after),
        (omitted, {**omitted_after, "proxy_url": None}),
        ({**omitted, "proxy_url": "http://127.0.0.1:8787"}, omitted_after),
        (omitted, {**omitted_after, "proxy_url": "http://127.0.0.1:8787"}),
    ):
        delta = proxy_compression_delta(before, after)
        assert delta["requests_total"] is None
        assert delta["traffic_observed"] is False
        assert delta["compression_observed"] is False


def test_proxy_compression_delta_preserves_legacy_snapshots_without_proxy_url() -> None:
    before: dict[str, object] = {
        "reachable": True,
        "requests_total": 1,
        "requests_compressed": 0,
        "tokens_removed": 0,
        "tokens_before": 0,
    }
    after: dict[str, object] = {
        "reachable": True,
        "requests_total": 6,
        "requests_compressed": 3,
        "tokens_removed": 120,
        "tokens_before": 500,
    }

    delta = proxy_compression_delta(before, after)

    assert delta["requests_total"] == 5
    assert delta["requests_compressed"] == 3
    assert delta["traffic_observed"] is True
    assert delta["compression_observed"] is True


def test_write_headroom_evidence_preserves_dns_absolute_name_distinction(tmp_path: Path) -> None:
    metadata = _prepare_profile(tmp_path, context_engine="headroom")
    relative_before = {**_counters(total=1, compressed=0), "proxy_url": "http://proxy.internal:8787"}
    rooted_after = {**_counters(total=10, compressed=5), "proxy_url": "http://proxy.internal.:8787"}

    mismatched_updates = write_headroom_evidence(
        output_dir=tmp_path / "mismatched",
        instance_id="case-1",
        metadata=metadata,
        proxy_delta=proxy_compression_delta(relative_before, rooted_after),
        workers=1,
    )
    mismatched_evidence = json.loads(
        Path(mismatched_updates["openclaw_headroom_evidence_path"]).read_text(encoding="utf-8")
    )
    assert mismatched_updates["openclaw_headroom_evidence_strong"] == "false"
    assert mismatched_updates["openclaw_headroom_proxy_traffic_observed"] == "false"
    assert mismatched_updates["openclaw_headroom_proxy_compression_observed"] == "false"
    assert mismatched_evidence["strong"] is False
    assert mismatched_evidence["proxy"]["attribution_scope"] == "instance"
    assert mismatched_evidence["proxy"]["requests_total"] is None

    rooted_before = {**_counters(total=1, compressed=0), "proxy_url": "HTTP://PROXY.INTERNAL.:8787/"}
    matched_updates = write_headroom_evidence(
        output_dir=tmp_path / "matched",
        instance_id="case-1",
        metadata=metadata,
        proxy_delta=proxy_compression_delta(rooted_before, rooted_after),
        workers=1,
    )
    matched_evidence = json.loads(Path(matched_updates["openclaw_headroom_evidence_path"]).read_text(encoding="utf-8"))
    assert matched_updates["openclaw_headroom_evidence_strong"] == "true"
    assert matched_updates["openclaw_headroom_proxy_traffic_observed"] == "true"
    assert matched_updates["openclaw_headroom_proxy_compression_observed"] == "true"
    assert matched_evidence["proxy"]["attribution_scope"] == "instance"
    assert matched_evidence["proxy"]["requests_compressed"] == 5


@pytest.mark.parametrize(
    ("declaration", "requested", "neighbor"),
    [
        ("TEXT COLLATE NOCASE", "session-1", "SESSION-1"),
        ("TEXT COLLATE RTRIM", "session-1", "session-1 "),
        ("NUMERIC", "001", 1),
    ],
)
def test_headroom_scopes_sqlite_to_exact_session(
    tmp_path: Path, declaration: str, requested: str, neighbor: str | int
) -> None:
    metadata = _prepare_profile(tmp_path, context_engine="headroom")
    metadata["session_id"] = requested
    agent = Path(metadata["openclaw_profile_dir"]) / "agents/case-1"
    (agent / "sessions/session-1.jsonl").unlink()
    store = agent / "agent/openclaw-agent.sqlite"
    store.parent.mkdir()
    with closing(sqlite3.connect(store)) as connection, connection:
        connection.execute(f"CREATE TABLE transcript_events (session_id {declaration}, event_json TEXT)")
        event = json.dumps({"message": {"content": [{"type": "toolCall", "name": "headroom_retrieve"}]}})
        connection.execute("INSERT INTO transcript_events VALUES (?, ?)", (neighbor, event))
        if isinstance(neighbor, str):
            connection.execute("INSERT INTO transcript_events VALUES (?, '{}')", (requested,))
    updates = write_headroom_evidence(output_dir=tmp_path / "run", instance_id="case-1", metadata=metadata)
    evidence = json.loads(Path(updates["openclaw_headroom_evidence_path"]).read_bytes())
    assert evidence["reasons"]["headroom_tool_call_count"] == (0 if isinstance(neighbor, str) else None)
    assert evidence["session"]["source"] == ("sqlite" if isinstance(neighbor, str) else "unobservable")


@pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 31), reason="SQLite generated columns")
def test_headroom_scopes_sqlite_to_generated_metadata(tmp_path: Path) -> None:
    metadata = _prepare_profile(tmp_path, context_engine="headroom")
    agent = Path(metadata["openclaw_profile_dir"]) / "agents/case-1"
    (agent / "sessions/session-1.jsonl").unlink()
    store = agent / "agent/openclaw-agent.sqlite"
    store.parent.mkdir()
    with closing(sqlite3.connect(store)) as connection, connection:
        connection.execute(
            "CREATE TABLE transcript_events (session_id TEXT, event_json TEXT, owner TEXT, "
            "INSTANCE_ID TEXT AS (owner) VIRTUAL)"
        )
        event = json.dumps({"message": {"content": [{"type": "toolCall", "name": "headroom_retrieve"}]}})
        for owner in ("case-1", "case-2"):
            connection.execute("INSERT INTO transcript_events VALUES ('session-1', ?, ?)", (event, owner))
    updates = write_headroom_evidence(output_dir=tmp_path / "run", instance_id="case-1", metadata=metadata)
    evidence = json.loads(Path(updates["openclaw_headroom_evidence_path"]).read_bytes())
    assert evidence["session"]["line_count"] == evidence["reasons"]["headroom_tool_call_count"] == 1


def test_headroom_sqlite_tolerates_non_utf8_text_event_json_rows(tmp_path: Path) -> None:
    metadata = _prepare_profile(tmp_path / "mixed", context_engine="headroom")
    agent = Path(metadata["openclaw_profile_dir"]) / "agents" / "case-1"
    (agent / "sessions" / "session-1.jsonl").unlink()
    store = agent / "agent" / "openclaw-agent.sqlite"
    store.parent.mkdir(parents=True)
    valid_event = json.dumps(
        {
            "text": "\ufffd",
            "message": {"role": "assistant", "content": [{"type": "toolCall", "name": "headroom_retrieve"}]},
        }
    )
    with closing(sqlite3.connect(store)) as connection, connection:
        connection.execute("CREATE TABLE transcript_events (session_id TEXT, event_json TEXT, seq INTEGER)")
        connection.execute("INSERT INTO transcript_events VALUES ('session-1', CAST(X'fffe' AS TEXT), 1)")
        connection.execute(
            "INSERT INTO transcript_events VALUES ('session-1', CAST(X'7b2274657874223a22ff227d' AS TEXT), 2)"
        )
        connection.execute("INSERT INTO transcript_events VALUES ('session-1', ?, 3)", ("\ufeff" + valid_event,))

    updates = write_headroom_evidence(output_dir=tmp_path / "run-mixed", instance_id="case-1", metadata=metadata)
    evidence = json.loads(Path(updates["openclaw_headroom_evidence_path"]).read_text(encoding="utf-8"))
    assert evidence["session"]["source"] == "sqlite"
    assert evidence["session"]["observation_status"] == "partial"
    assert evidence["session"]["exists"] is True
    assert evidence["session"]["line_count"] == 1
    assert evidence["session"]["tool_call_count"] == 1
    assert evidence["reasons"]["headroom_tool_call_count"] == 1

    all_bad_meta = _prepare_profile(tmp_path / "all-bad", context_engine="headroom")
    all_bad_agent = Path(all_bad_meta["openclaw_profile_dir"]) / "agents" / "case-1"
    (all_bad_agent / "sessions" / "session-1.jsonl").unlink()
    all_bad_store = all_bad_agent / "agent" / "openclaw-agent.sqlite"
    all_bad_store.parent.mkdir(parents=True)
    with closing(sqlite3.connect(all_bad_store)) as connection, connection:
        connection.execute("CREATE TABLE transcript_events (session_id TEXT, event_json TEXT, seq INTEGER)")
        connection.execute("INSERT INTO transcript_events VALUES ('session-1', CAST(X'fffe' AS TEXT), 1)")

    bad_updates = write_headroom_evidence(output_dir=tmp_path / "run-bad", instance_id="case-1", metadata=all_bad_meta)
    bad_evidence = json.loads(Path(bad_updates["openclaw_headroom_evidence_path"]).read_text(encoding="utf-8"))
    assert bad_evidence["session"]["source"] == "sqlite"
    assert bad_evidence["session"]["observation_status"] == "partial"
    assert bad_evidence["session"]["exists"] is True
    assert bad_evidence["session"]["line_count"] is None
    assert bad_evidence["reasons"]["headroom_tool_call_count"] is None


def test_headroom_sqlite_tolerates_non_utf8_text_identity_and_timestamp_columns(tmp_path: Path) -> None:
    metadata = _prepare_profile(tmp_path / "windowed", context_engine="headroom")
    agent = Path(metadata["openclaw_profile_dir"]) / "agents" / "case-1"
    (agent / "sessions" / "session-1.jsonl").unlink()
    store = agent / "agent" / "openclaw-agent.sqlite"
    store.parent.mkdir(parents=True)
    event_no_ts = json.dumps({"message": {"content": [{"type": "toolCall", "name": "headroom_retrieve"}]}})
    event_with_ts = json.dumps(
        {"timestamp_ns": 1500, "message": {"content": [{"type": "toolCall", "name": "headroom_retrieve"}]}}
    )
    with closing(sqlite3.connect(store)) as connection, connection:
        connection.execute(
            "CREATE TABLE transcript_events "
            "(session_id TEXT, agent_id TEXT, instance_id TEXT, created_at_ns TEXT, created_at TEXT, timestamp TEXT, "
            "event_json TEXT, seq INTEGER)"
        )
        # Non-UTF-8 agent_id / instance_id rows are excluded cleanly without crashing or wiping valid rows.
        connection.execute(
            "INSERT INTO transcript_events VALUES "
            "('session-1', CAST(X'fffe' AS TEXT), 'case-1', NULL, '1970-01-01T00:00:00.000001500Z', NULL, ?, 1)",
            (event_no_ts,),
        )
        connection.execute(
            "INSERT INTO transcript_events VALUES "
            "('session-1', 'case-1', CAST(X'fffe' AS TEXT), NULL, '1970-01-01T00:00:00.000001500Z', NULL, ?, 2)",
            (event_no_ts,),
        )
        # Non-UTF-8 created_at_ns and created_at with no fallback timestamp are skipped under an active window.
        connection.execute(
            "INSERT INTO transcript_events VALUES "
            "('session-1', 'case-1', 'case-1', CAST(X'fffe' AS TEXT), CAST(X'fffe' AS TEXT), NULL, ?, 3)",
            (event_no_ts,),
        )
        # Non-UTF-8 created_at still keeps the row when the JSON event supplies a valid timestamp.
        connection.execute(
            "INSERT INTO transcript_events VALUES "
            "('session-1', 'case-1', 'case-1', NULL, CAST(X'fffe' AS TEXT), NULL, ?, 4)",
            (event_with_ts,),
        )
        # Non-UTF-8 created_at_ns and created_at fall through cleanly to a valid secondary timestamp column.
        connection.execute(
            "INSERT INTO transcript_events VALUES "
            "('session-1', 'case-1', 'case-1', CAST(X'fffe' AS TEXT), CAST(X'fffe' AS TEXT), "
            "'1970-01-01T00:00:00.000001500Z', ?, 5)",
            (event_no_ts,),
        )
        # Non-UTF-8 session_id row is excluded by SQLite COLLATE BINARY.
        connection.execute(
            "INSERT INTO transcript_events VALUES "
            "(CAST(X'fffe' AS TEXT), 'case-1', 'case-1', CAST(X'fffe' AS TEXT), CAST(X'fffe' AS TEXT), "
            "CAST(X'fffe' AS TEXT), CAST(X'fffe' AS TEXT), 6)"
        )

    metadata.update({"started_at_ns": "1000", "ended_at_ns": "2000"})
    updates = write_headroom_evidence(output_dir=tmp_path / "run-windowed", instance_id="case-1", metadata=metadata)
    evidence = json.loads(Path(updates["openclaw_headroom_evidence_path"]).read_text(encoding="utf-8"))
    assert evidence["session"]["source"] == "sqlite"
    assert evidence["session"]["observation_status"] == "observed"
    assert evidence["session"]["line_count"] == 2
    assert evidence["reasons"]["headroom_tool_call_count"] == 2

    # Without a time window or agent/instance filter, non-UTF-8 text in optional columns still preserves the row.
    unscoped_store = tmp_path / "unscoped.sqlite"
    with closing(sqlite3.connect(unscoped_store)) as connection, connection:
        connection.execute(
            "CREATE TABLE transcript_events "
            "(session_id TEXT, agent_id TEXT, created_at TEXT, event_json TEXT, seq INTEGER)"
        )
        connection.execute(
            "INSERT INTO transcript_events VALUES ('session-1', CAST(X'fffe' AS TEXT), CAST(X'fffe' AS TEXT), ?, 1)",
            (event_no_ts,),
        )
    summary = _summarize_session_jsonl(None, unscoped_store, "session-1", agent_id="   ", instance_id=None)
    assert summary["source"] == "sqlite"
    assert summary["observation_status"] == "observed"
    assert summary["line_count"] == 1
    assert summary["headroom_tool_call_count"] == 1


def test_headroom_matches_optional_id_strips_padded_expected_values(tmp_path: Path) -> None:
    assert _matches_optional_id("case-1", "  case-1  ") is True
    assert _matches_optional_id("  case-1  ", " case-1 ") is True
    assert _matches_optional_id("other", " case-1 ") is False
    assert _matches_optional_id("case-1", "   ") is True
    assert _matches_optional_id(b"\xff\xfe", " case-1 ") is False
    assert _matches_optional_id(b"\xff\xfe", "   ") is True

    metadata = _prepare_profile(tmp_path, context_engine="headroom")
    agent = Path(metadata["openclaw_profile_dir"]) / "agents" / "case-1"
    (agent / "sessions" / "session-1.jsonl").unlink()
    store = agent / "agent" / "openclaw-agent.sqlite"
    store.parent.mkdir(parents=True)
    matching_event = json.dumps(
        {
            "agent_id": "case-1",
            "instance_id": "case-1",
            "message": {"content": [{"type": "toolCall", "name": "headroom_retrieve"}]},
        }
    )
    other_event = json.dumps(
        {
            "agent_id": "other-agent",
            "instance_id": "other-case",
            "message": {"content": [{"type": "toolCall", "name": "headroom_retrieve"}]},
        }
    )
    with closing(sqlite3.connect(store)) as connection, connection:
        connection.execute(
            "CREATE TABLE transcript_events (session_id TEXT, agent_id TEXT, instance_id TEXT, event_json TEXT, seq INTEGER)"
        )
        connection.execute(
            "INSERT INTO transcript_events VALUES ('session-1', 'case-1', 'case-1', ?, 1)",
            (matching_event,),
        )
        connection.execute(
            "INSERT INTO transcript_events VALUES ('session-1', 'other-agent', 'other-case', ?, 2)",
            (other_event,),
        )

    metadata["agent_id"] = "  case-1  "
    metadata["session_id"] = "  session-1  "
    updates = write_headroom_evidence(output_dir=tmp_path / "run", instance_id="  case-1  ", metadata=metadata)
    evidence = json.loads(Path(updates["openclaw_headroom_evidence_path"]).read_text(encoding="utf-8"))
    assert evidence["session"]["source"] == "sqlite"
    assert evidence["session"]["observation_status"] == "observed"
    assert evidence["session"]["line_count"] == 1
    assert evidence["reasons"]["headroom_tool_call_count"] == 1
