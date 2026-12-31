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

"""Regression tests for OpenClaw evidence probe failure modes."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import urllib.request
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from swe_runner.agents.openclaw.evidence_probes import (
    plugin_config_probe,
    read_json_file,
    write_evidence_json,
)
from swe_runner.agents.openclaw.headroom_evidence import (
    _matches_optional_id,
    _parse_time_ns,
    write_headroom_evidence,
)
from swe_runner.agents.openclaw.headroom_proxy import (
    fetch_proxy_counters,
    proxy_compression_delta,
    resolve_proxy_url,
)
from swe_runner.agents.openclaw.tokenless_evidence import (
    _extract_exec_command,
    _is_rtk_command,
    _raw_output_tokenless_summary,
    write_tokenless_evidence,
)


def _deep_json_payload(depth: int = 2000) -> str:
    return ("[" * depth) + "0" + ("]" * depth)


def _raise_recursion_error(*_args: object, **_kwargs: object) -> object:
    raise RecursionError("maximum recursion depth exceeded")


def _stats_snapshot(
    *,
    total: object = 10,
    compressed: object = 5,
    tokens_removed: object = 1000,
    tokens_before: object = 4000,
    reachable: bool = True,
) -> dict[str, object]:
    return {
        "proxy_url": "http://127.0.0.1:8801",
        "reachable": reachable,
        "error": None,
        "requests_total": total,
        "requests_compressed": compressed,
        "tokens_removed": tokens_removed,
        "tokens_before": tokens_before,
    }


def _make_headroom_profile(tmp_path: Path, *, with_jsonl: bool = True) -> dict[str, str]:
    profile_dir = tmp_path / "profile"
    sessions_dir = profile_dir / "agents" / "case-1" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    ext_dir = profile_dir / "extensions" / "headroom"
    ext_dir.mkdir(parents=True, exist_ok=True)
    (ext_dir / "openclaw.plugin.json").write_text('{"id":"headroom"}', encoding="utf-8")

    config_path = profile_dir / "openclaw.json"
    config_path.write_text(
        json.dumps({"plugins": {"entries": {"headroom": {"enabled": True}}, "slots": {"contextEngine": "headroom"}}}),
        encoding="utf-8",
    )
    if with_jsonl:
        event = {"message": {"role": "assistant", "content": [{"type": "toolCall", "name": "headroom_retrieve", "arguments": {}}]}}
        (sessions_dir / "session-1.jsonl").write_text(json.dumps(event) + "\n", encoding="utf-8")

    return {
        "agent_id": "case-1",
        "session_id": "session-1",
        "openclaw_profile_dir": str(profile_dir),
        "openclaw_config_path": str(config_path),
    }


def _make_tokenless_profile(tmp_path: Path) -> tuple[dict[str, str], Path]:
    profile_dir = tmp_path / "profile"
    sessions_dir = profile_dir / "agents" / "case-1" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    ext_dir = profile_dir / "extensions" / "tokenless"
    ext_dir.mkdir(parents=True, exist_ok=True)
    (ext_dir / "openclaw.plugin.json").write_text('{"id":"tokenless"}', encoding="utf-8")

    config_path = profile_dir / "openclaw.json"
    config_path.write_text(json.dumps({"plugins": {"entries": {"tokenless": {"enabled": True}}}}), encoding="utf-8")

    workspace_root = tmp_path / "workspace"
    binary = workspace_root / ".runner" / "tokenless" / "bin" / "tokenless"
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    return (
        {
            "agent_id": "case-1",
            "session_id": "session-1",
            "openclaw_profile_dir": str(profile_dir),
            "openclaw_config_path": str(config_path),
            "openclaw_workspace_root": str(workspace_root),
        },
        sessions_dir / "session-1.jsonl",
    )


def _start_stats_server(payload_bytes: bytes, *, status_code: int = 200) -> tuple[HTTPServer, str, threading.Thread]:
    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path != "/stats":
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload_bytes)))
            self.end_headers()
            self.wfile.write(payload_bytes)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return None

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}", thread


# ---------------------------------------------------------------------------
# headroom_proxy tests
# ---------------------------------------------------------------------------


def test_resolve_proxy_url_tolerates_os_errors_invalid_utf8_and_recursion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    binary_cfg = tmp_path / "binary.json"
    binary_cfg.write_bytes(b"\xff\xfe\x00\x80")
    assert resolve_proxy_url(binary_cfg) is None

    deep_cfg = tmp_path / "deep.json"
    deep_cfg.write_text(_deep_json_payload(), encoding="utf-8")
    assert resolve_proxy_url(deep_cfg) is None
    with patch("swe_runner.agents.openclaw.headroom_proxy.json.loads", side_effect=_raise_recursion_error):
        assert resolve_proxy_url(deep_cfg) is None

    unreadable = tmp_path / "unreadable.json"
    unreadable.write_text('{"plugins": {}}', encoding="utf-8")
    monkeypatch.setattr(Path, "is_file", lambda self: (_ for _ in ()).throw(PermissionError("denied")))
    assert resolve_proxy_url(unreadable) is None


def test_resolve_proxy_url_handles_read_permission_error_and_symlink_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if hasattr(os, "symlink"):
        loop = tmp_path / "loop.json"
        try:
            loop.symlink_to(loop)
        except OSError:
            pass
        else:
            assert resolve_proxy_url(loop) is None

    cfg = tmp_path / "cfg.json"
    cfg.write_text('{"plugins": {"entries": {"headroom": {"config": {"proxyUrl": "http://127.0.0.1:8801"}}}}}', encoding="utf-8")
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **kw: (_ for _ in ()).throw(PermissionError("denied")))
    assert resolve_proxy_url(cfg) is None


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "file:///etc/passwd",
        "ftp://127.0.0.1:8801",
        "http://",
        "http://user:pass@127.0.0.1:8801",
        "http://127.0.0.1:8801?token=secret",
        "http://127.0.0.1:8801#frag",
        "http://127.0.0.1:notaport",
        "http://127.0.0.1:8801\r\nX-Injected: 1",
        "127.0.0.1:8801",
        "http://[bad",
        "http://[::1",
        "http://[::1]x/",
    ],
)
def test_resolve_proxy_url_rejects_unsafe_or_malformed_urls(tmp_path: Path, bad_url: str) -> None:
    cfg = tmp_path / "openclaw.json"
    cfg.write_text(
        json.dumps({"plugins": {"entries": {"headroom": {"config": {"proxyUrl": bad_url}}}}}),
        encoding="utf-8",
    )
    assert resolve_proxy_url(cfg) is None


@pytest.mark.parametrize("url", ["http://[::1]", "https://[2001:db8::1]:8443/api"])
def test_resolve_proxy_url_keeps_valid_bracketed_hosts(tmp_path: Path, url: str) -> None:
    cfg = tmp_path / "openclaw.json"
    cfg.write_text(json.dumps({"plugins": {"entries": {"headroom": {"config": {"proxyUrl": url}}}}}), encoding="utf-8")
    assert resolve_proxy_url(cfg) == url


@pytest.mark.parametrize("malformed_url", ["http://[bad", "http://[::1", "http://[::1]x/", "http://[::1]x:8080/"])
def test_fetch_proxy_counters_reports_malformed_bracketed_url(malformed_url: str) -> None:
    with patch.object(urllib.request, "urlopen") as mock_open:
        snapshot = fetch_proxy_counters(malformed_url)

    mock_open.assert_not_called()
    assert snapshot["reachable"] is False
    assert snapshot["error"] == "ValueError: proxy_url is not a valid URL"


def test_fetch_proxy_counters_blocks_file_scheme_without_reading_local_file(tmp_path: Path) -> None:
    secret_file = tmp_path / "stats"
    secret_file.write_text(
        json.dumps({"requests": {"total": 99}, "summary": {"compression": {"requests_compressed": 99}}}),
        encoding="utf-8",
    )
    file_url = tmp_path.as_uri()
    with patch.object(urllib.request, "urlopen") as mock_open:
        snapshot = fetch_proxy_counters(file_url)

    mock_open.assert_not_called()
    assert snapshot["reachable"] is False
    assert snapshot["requests_total"] is None
    assert isinstance(snapshot["error"], str) and "unsupported proxy_url scheme" in snapshot["error"]


def test_fetch_proxy_counters_bypasses_ambient_http_proxy_for_loopback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = json.dumps(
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
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
        monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
        monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
        monkeypatch.setenv("https_proxy", "http://127.0.0.1:1")
        monkeypatch.delenv("NO_PROXY", raising=False)
        monkeypatch.delenv("no_proxy", raising=False)

        snapshot = fetch_proxy_counters(f"{base_url}/")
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


def test_fetch_proxy_counters_handles_deep_json_recursion_and_non_2xx_status() -> None:
    server, base_url, thread = _start_stats_server(b'{"requests": {"total": 5}}')
    try:
        with patch("swe_runner.agents.openclaw.headroom_proxy.json.loads", side_effect=_raise_recursion_error):
            deep_snapshot = fetch_proxy_counters(base_url)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert deep_snapshot["reachable"] is False
    assert isinstance(deep_snapshot["error"], str) and deep_snapshot["error"].startswith("RecursionError:")

    class _BadStatusResponse:
        status = 302

        def __enter__(self) -> _BadStatusResponse:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def read(self) -> bytes:
            return b'{"requests": {"total": 5}}'

    with patch.object(urllib.request, "urlopen", return_value=_BadStatusResponse()):
        bad_status = fetch_proxy_counters("http://fixture.invalid")

    assert bad_status["reachable"] is False
    assert bad_status["error"] == "HTTPError: HTTP 302"
    assert bad_status["requests_total"] is None


def test_proxy_compression_delta_rejects_booleans_mid_run_resets_and_inconsistent_counts() -> None:
    bool_delta = proxy_compression_delta(
        _stats_snapshot(total=False, compressed=False, tokens_removed=0, tokens_before=0),
        _stats_snapshot(total=True, compressed=True, tokens_removed=100, tokens_before=200),
    )
    assert bool_delta["requests_total"] is None
    assert bool_delta["requests_compressed"] is None
    assert bool_delta["traffic_observed"] is False
    assert bool_delta["compression_observed"] is False

    # Proxy restarted mid-run and handled more requests after restart than before,
    # yet token counters dropped sharply below the pre-run snapshot.
    reset_delta = proxy_compression_delta(
        _stats_snapshot(total=5, compressed=2, tokens_removed=20000, tokens_before=50000),
        _stats_snapshot(total=6, compressed=3, tokens_removed=400, tokens_before=1200),
    )
    assert reset_delta["requests_total"] == 1
    assert reset_delta["tokens_before"] == -48800
    assert reset_delta["tokens_removed"] == -19600
    assert reset_delta["traffic_observed"] is False
    assert reset_delta["compression_observed"] is False

    # Compressed request count cannot exceed total requests processed in the window.
    inconsistent_delta = proxy_compression_delta(
        _stats_snapshot(total=10, compressed=4, tokens_removed=100, tokens_before=500),
        _stats_snapshot(total=12, compressed=9, tokens_removed=200, tokens_before=900),
    )
    assert inconsistent_delta["requests_total"] == 2
    assert inconsistent_delta["requests_compressed"] == 5
    assert inconsistent_delta["traffic_observed"] is True
    assert inconsistent_delta["compression_observed"] is False


# ---------------------------------------------------------------------------
# evidence_probes tests
# ---------------------------------------------------------------------------


def test_json_probes_survive_deeply_nested_recursion_bomb(tmp_path: Path) -> None:
    bomb = tmp_path / "bomb.json"
    bomb.write_text(_deep_json_payload(), encoding="utf-8")

    with patch("swe_runner.agents.openclaw.evidence_probes.json.loads", side_effect=_raise_recursion_error):
        read_res = read_json_file(bomb)
        cfg_res = plugin_config_probe(bomb, "headroom")
    assert read_res == {"path": str(bomb), "exists": True, "content": None}
    assert cfg_res["exists"] is True
    assert cfg_res["entry_enabled"] is None
    assert cfg_res["context_engine_slot"] is None


def test_write_evidence_json_disambiguates_collisions_and_preserves_reruns(tmp_path: Path) -> None:
    first_path = write_evidence_json(
        tmp_path,
        "openclaw-headroom-evidence",
        "org/repo#12",
        {"instance_id": "org/repo#12", "value": 1},
    )
    assert first_path is not None
    assert first_path.name == "org-repo-12.json"

    # Rerunning the exact same instance_id updates the primary file in place atomically.
    rerun_path = write_evidence_json(
        tmp_path,
        "openclaw-headroom-evidence",
        "org/repo#12",
        {"instance_id": "org/repo#12", "value": 2},
    )
    assert rerun_path == first_path
    assert json.loads(first_path.read_text(encoding="utf-8"))["value"] == 2

    # A different instance_id that normalizes to the same stem must not overwrite the first file.
    second_path = write_evidence_json(
        tmp_path,
        "openclaw-headroom-evidence",
        "org-repo-12",
        {"instance_id": "org-repo-12", "value": 3},
    )
    assert second_path is not None
    assert second_path != first_path
    assert second_path.name.startswith("org-repo-12-")
    assert json.loads(first_path.read_text(encoding="utf-8")) == {"instance_id": "org/repo#12", "value": 2}
    assert json.loads(second_path.read_text(encoding="utf-8")) == {"instance_id": "org-repo-12", "value": 3}

    # No stray .tmp files left behind.
    leftovers = list((tmp_path / "openclaw-headroom-evidence").glob("*.tmp"))
    assert leftovers == []


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_write_evidence_json_rejects_nonfinite_floats(tmp_path: Path, value: float) -> None:
    target = write_evidence_json(tmp_path, "evidence", "case-1", {"instance_id": "case-1", "value": 1})
    assert target is not None
    original = target.read_bytes()

    with pytest.raises(ValueError, match="Out of range float"):
        write_evidence_json(tmp_path, "evidence", "case-1", {"instance_id": "case-1", "value": value})

    assert target.read_bytes() == original


def test_write_evidence_json_guards_symlinks_and_write_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_out = tmp_path / "real_out"
    real_out.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text('{"sentinel": true}', encoding="utf-8")

    # Symlinked evidence_dir must be refused rather than writing outside output_dir.
    if hasattr(os, "symlink"):
        escaped_dir = tmp_path / "escaped"
        escaped_dir.mkdir()
        link_subdir = real_out / "openclaw-tokenless-evidence"
        try:
            link_subdir.symlink_to(escaped_dir, target_is_directory=True)
        except OSError:
            pass
        else:
            assert write_evidence_json(real_out, "openclaw-tokenless-evidence", "case-1", {"instance_id": "case-1"}) is None
            assert list(escaped_dir.iterdir()) == []

        # Symlinked target file inside a regular evidence dir is replaced atomically
        # without clobbering the referent file outside.
        target_dir = tmp_path / "safe_out" / "openclaw-headroom-evidence"
        target_dir.mkdir(parents=True)
        link_file = target_dir / "case-1.json"
        try:
            link_file.symlink_to(outside)
        except OSError:
            pass
        else:
            written = write_evidence_json(
                tmp_path / "safe_out",
                "openclaw-headroom-evidence",
                "case-1",
                {"instance_id": "case-1", "sentinel": False},
            )
            assert written == link_file
            assert not link_file.is_symlink()
            assert json.loads(outside.read_text(encoding="utf-8")) == {"sentinel": True}
            assert json.loads(link_file.read_text(encoding="utf-8"))["sentinel"] is False

    # Unwritable output path returns None instead of crashing callers.
    blocking_file = tmp_path / "not_a_dir"
    blocking_file.write_text("file", encoding="utf-8")
    assert write_evidence_json(blocking_file, "openclaw-headroom-evidence", "case-1", {"instance_id": "case-1"}) is None

    # Simulated os.replace failure cleans up temporary file and returns None.
    monkeypatch.setattr(os, "replace", lambda src, dst: (_ for _ in ()).throw(PermissionError("readonly")))
    fail_out = tmp_path / "fail_out"
    assert write_evidence_json(fail_out, "openclaw-headroom-evidence", "case-1", {"instance_id": "case-1"}) is None
    assert list((fail_out / "openclaw-headroom-evidence").glob("*.tmp")) == []


# ---------------------------------------------------------------------------
# tokenless_evidence tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("rtk git status", True),
        ("rtk\tpytest -q", True),
        ("/workspace/.runner/tokenless/bin/rtk git diff", True),
        ("NO_COLOR=1 GIT_PAGER=cat rtk git log", True),
        ("ENV_A=foo /usr/local/bin/rtk ls", True),
        ("rtk-wrapper git status", False),
        ("/usr/local/bin/rtk-tool ls", False),
        ("echo rtk git status", False),
        ("while rtk git status; do :; done", True),
        ("until rtk git status; do :; done", True),
        ("time rtk git status", True),
        ("time -p rtk git status", True),
        ("time -- rtk git status", True),
        ("case x in a) rtk git status;; esac", True),
        ("run() { rtk git status; }", True),
        ("while read -r rtk; do echo $rtk; done", False),
        ("time echo rtk", False),
        ("time -p -p rtk git status", False),
        ("case rtk in a) echo hi;; esac", False),
        ("NO_COLOR=1", False),
        ("", False),
    ],
)
def test_is_rtk_command_matches_invocations_and_rejects_false_prefixes(command: str, expected: bool) -> None:
    assert _is_rtk_command(command) is expected


def test_extract_exec_command_handles_json_strings_dicts_and_malformed_inputs() -> None:
    assert _extract_exec_command({"command": "rtk git status"}) == "rtk git status"
    assert _extract_exec_command('{"command": "rtk pytest"}') == "rtk pytest"
    assert _extract_exec_command("  {invalid json") is None
    assert _extract_exec_command(_deep_json_payload()) is None
    assert _extract_exec_command('["rtk", "ls"]') is None
    assert _extract_exec_command({"command": 123}) is None


def test_tokenless_evidence_detects_json_string_args_and_ansi_colored_markers(tmp_path: Path) -> None:
    metadata, session_file = _make_tokenless_profile(tmp_path)
    session_lines = [
        {
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "toolCall", "name": "exec", "arguments": json.dumps({"command": "NO_COLOR=1 /opt/bin/rtk pytest -q"})},
                    {"type": "toolCall", "name": "exec", "arguments": json.dumps({"command": "rtk-other --version"})},
                    {"type": "toolCall", "name": "exec", "arguments": "{broken-json"},
                ],
            }
        }
    ]
    session_file.write_text("\n".join(json.dumps(row) for row in session_lines) + "\n", encoding="utf-8")

    huge_suffix = "x" * 2500
    colored_output = (
        "\x1b[32m[tokenless]\x1b[0m OpenClaw plugin registered \x1b]0;title\x07\r\n"
        f"\x1b[36m[tokenless:rtk]\x1b[0m rewrote exec {huge_suffix}\r\n"
        "\x1b[35m[tokenless:post-tool]\x1b[0m optimized exec\r\n"
    )

    updates = write_tokenless_evidence(
        output_dir=tmp_path / "run",
        instance_id="case-1",
        metadata=metadata,
        raw_output=colored_output,
    )

    assert updates["openclaw_tokenless_evidence_strong"] == "true"
    assert updates["openclaw_tokenless_plugin_loaded"] == "true"
    assert updates["openclaw_tokenless_hook_seen"] == "true"
    assert updates["openclaw_tokenless_exec_tool_calls"] == "3"

    evidence = json.loads(Path(updates["openclaw_tokenless_evidence_path"]).read_text(encoding="utf-8"))
    assert evidence["session"]["rtk_command_count"] == 1
    assert evidence["raw_output"]["plugin_registered"] is True
    assert evidence["raw_output"]["rtk_rewrite"] is True
    assert evidence["raw_output"]["response_compression"] is True
    assert all(len(line) <= 500 for line in evidence["raw_output"]["sample_marker_lines"])
    assert all(len(line) <= 500 for line in evidence["raw_output"]["sample_rtk_rewrite_lines"])

    none_summary = _raw_output_tokenless_summary(None)
    assert none_summary["plugin_registered"] is False
    assert none_summary["marker_line_count"] == 0


# ---------------------------------------------------------------------------
# headroom_evidence tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "assume_ns", "expected"),
    [
        (1765000000.125, False, 1765000000125000000),
        ("1765000000.125", False, 1765000000125000000),
        (1765000000125.5, False, 1765000000125500000),
        ("1765000000125.5", False, 1765000000125500000),
        (float("nan"), False, None),
        (float("inf"), False, None),
        (float("-inf"), False, None),
        (True, False, None),
        (False, True, None),
    ],
)
def test_parse_time_ns_handles_floats_decimal_strings_and_invalid_values(
    raw: object, assume_ns: bool, expected: int | None
) -> None:
    assert _parse_time_ns(raw, assume_ns=assume_ns) == expected


def test_matches_optional_id_rejects_non_string_foreign_ids() -> None:
    assert _matches_optional_id(None, "case-1") is True
    assert _matches_optional_id("", "case-1") is True
    assert _matches_optional_id("  case-1 ", "case-1") is True
    assert _matches_optional_id("other", "case-1") is False
    assert _matches_optional_id(999, "case-1") is False
    assert _matches_optional_id(["case-1"], "case-1") is False
    assert _matches_optional_id({"id": "case-1"}, "case-1") is False


def test_headroom_evidence_sqlite_handles_float_timestamps_mixed_case_and_foreign_ids(tmp_path: Path) -> None:
    metadata = _make_headroom_profile(tmp_path, with_jsonl=False)
    metadata["started_at"] = "1765000000.000"
    metadata["ended_at"] = "1765000010.000"

    store = Path(metadata["openclaw_profile_dir"]) / "agents" / "case-1" / "agent" / "openclaw-agent.sqlite"
    store.parent.mkdir(parents=True, exist_ok=True)
    in_window_event = json.dumps(
        {"timestamp": 1765000005.25, "message": {"content": [{"type": "toolCall", "name": "headroom_retrieve"}]}}
    )
    out_window_event = json.dumps(
        {"timestamp": 1765000099.5, "message": {"content": [{"type": "toolCall", "name": "headroom_retrieve"}]}}
    )
    foreign_id_event = json.dumps(
        {"agent_id": 999, "timestamp": 1765000006.0, "message": {"content": [{"type": "toolCall", "name": "headroom_retrieve"}]}}
    )

    with closing(sqlite3.connect(store)) as conn, conn:
        conn.execute(
            "CREATE TABLE transcript_events (SESSION_ID TEXT, Event_Json TEXT, Agent_Id ANY, Created_At REAL, SEQ INTEGER)"
        )
        conn.execute("INSERT INTO transcript_events VALUES ('session-1', ?, 'case-1', 1765000005.25, 1)", (in_window_event,))
        conn.execute("INSERT INTO transcript_events VALUES ('session-1', ?, 'case-1', 1765000099.5, 2)", (out_window_event,))
        conn.execute("INSERT INTO transcript_events VALUES ('session-1', ?, NULL, 1765000006.0, 3)", (foreign_id_event,))
        conn.execute("INSERT INTO transcript_events VALUES ('session-1', ?, 42, 1765000007.0, 4)", (in_window_event,))

    updates = write_headroom_evidence(output_dir=tmp_path / "run", instance_id="case-1", metadata=metadata)
    evidence = json.loads(Path(updates["openclaw_headroom_evidence_path"]).read_text(encoding="utf-8"))
    assert evidence["session"]["source"] == "sqlite"
    assert evidence["session"]["observation_status"] == "observed"
    assert evidence["session"]["line_count"] == 1
    assert evidence["reasons"]["headroom_tool_call_count"] == 1


def test_headroom_evidence_sqlite_reports_partial_for_all_corrupt_or_deep_rows(tmp_path: Path) -> None:
    metadata = _make_headroom_profile(tmp_path, with_jsonl=False)
    store = Path(metadata["openclaw_profile_dir"]) / "agents" / "case-1" / "agent" / "openclaw-agent.sqlite"
    store.parent.mkdir(parents=True, exist_ok=True)

    with closing(sqlite3.connect(store)) as conn, conn:
        conn.execute("CREATE TABLE transcript_events (session_id TEXT, event_json BLOB, seq INTEGER)")
        conn.execute("INSERT INTO transcript_events VALUES ('session-1', ?, 1)", (b"\xff\xfeinvalid",))
        conn.execute("INSERT INTO transcript_events VALUES ('session-1', ?, 2)", (_deep_json_payload().encode("utf-8"),))

    updates = write_headroom_evidence(output_dir=tmp_path / "run", instance_id="case-1", metadata=metadata)
    evidence = json.loads(Path(updates["openclaw_headroom_evidence_path"]).read_text(encoding="utf-8"))
    assert evidence["session"]["source"] == "sqlite"
    assert evidence["session"]["observation_status"] == "partial"
    assert evidence["session"]["exists"] is True
    assert evidence["session"]["line_count"] is None
    assert evidence["reasons"]["headroom_tool_call_count"] is None


def test_write_headroom_evidence_rejects_boolean_workers_and_unwritable_output_dir(tmp_path: Path) -> None:
    metadata = _make_headroom_profile(tmp_path, with_jsonl=True)
    delta = proxy_compression_delta(
        _stats_snapshot(total=0, compressed=0, tokens_removed=0, tokens_before=0),
        _stats_snapshot(total=10, compressed=7, tokens_removed=500, tokens_before=2000),
    )

    updates = write_headroom_evidence(
        output_dir=tmp_path / "run", instance_id="case-1", metadata=metadata, proxy_delta=delta, workers=True
    )
    assert updates["openclaw_headroom_evidence_strong"] == "false"
    assert updates["openclaw_headroom_proxy_traffic_observed"] == "false"
    assert updates["openclaw_headroom_proxy_compression_observed"] == "false"
    evidence = json.loads(Path(updates["openclaw_headroom_evidence_path"]).read_text(encoding="utf-8"))
    assert evidence["proxy"]["attribution_scope"] == "arm"

    blocked_output = tmp_path / "blocked_output"
    blocked_output.write_text("regular file", encoding="utf-8")
    blocked_updates: dict[str, Any] = write_headroom_evidence(
        output_dir=blocked_output, instance_id="case-1", metadata=metadata, proxy_delta=delta, workers=1
    )
    assert blocked_updates["openclaw_headroom_evidence_path"] == ""
    assert blocked_updates["openclaw_headroom_evidence_strong"] == "true"
