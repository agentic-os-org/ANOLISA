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

"""Offline regressions for a multimodal first turn and its session index."""

import json
import os
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from ce_runner import agent
from ce_runner.session_files import SessionSnapshot

PREFIX = "agent:main:openai:"


def _config(port=18789, token="offline"):
    return {"gateway": {"port": port, "auth": {"token": token}}, "note": "中文配置"}


def _write(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    config = tmp_path / "openclaw.json"
    _write(config, _config())
    monkeypatch.setattr(agent, "OPENCLAW_CONFIG", str(config))
    monkeypatch.setattr(agent, "SESSIONS_DIR", str(tmp_path))
    monkeypatch.setattr(agent, "_tls", threading.local())
    monkeypatch.setattr(
        agent, "time", SimpleNamespace(monotonic=lambda: 1, sleep=lambda _: None)
    )
    return config


def _turn(directory, timeout=30):
    return agent._run_first_turn_via_api(
        "describe", [], [], timeout, None, str(directory)
    )


def test_gateway_credentials_accept_bom_prefixed_config(tmp_path, isolated):
    isolated.write_bytes(
        b"\xef\xbb\xbf" + json.dumps(_config(), ensure_ascii=False).encode("utf-8")
    )
    assert agent._gateway_credentials() == (18789, "offline")


@pytest.mark.parametrize("variable", ["HTTP_PROXY", "ALL_PROXY"])
def test_loopback_post_ignores_proxy_set_after_import(
    tmp_path, isolated, variable, monkeypatch
):
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, self.headers["Authorization"], payload["stream"]))
            (tmp_path / "answer.jsonl").write_bytes(b"answer")
            _write(
                tmp_path / "sessions.json",
                {PREFIX + "turn": {"updatedAt": 1, "sessionId": "answer"}},
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(b"data: [DONE]\n\n")

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        with socket.socket() as dead:
            dead.bind(("127.0.0.1", 0))
            proxy = f"http://127.0.0.1:{dead.getsockname()[1]}"
        # _common clears the environment when imported. Set both spellings afterwards.
        for key in ("HTTP_PROXY", "ALL_PROXY", "HTTPS_PROXY", "NO_PROXY"):
            for spelling in (key, key.lower()):
                monkeypatch.setenv(
                    spelling, proxy if key in (variable, "HTTPS_PROXY") else ""
                )
        _write(isolated, _config(server.server_port))
        thread = threading.Thread(
            target=server.serve_forever, args=(0.01,), daemon=True
        )
        thread.start()
        try:
            assert _turn(tmp_path) == str(tmp_path / "answer.jsonl")
        finally:
            server.shutdown()
            thread.join()
    assert calls == [("/v1/chat/completions", "Bearer offline", True)]
    assert os.environ[variable] == proxy
    assert agent.last_agent_error() == ""


def test_session_updates_accept_bom_prefixed_index(tmp_path):
    index = {
        PREFIX + "bom": {"updatedAt": 7, "sessionId": "bom"},
        "other:session": {"updatedAt": 9},
    }
    (tmp_path / "sessions.json").write_bytes(
        b"\xef\xbb\xbf" + json.dumps(index).encode("utf-8")
    )
    assert [ts for ts, _ in agent._session_updates(tmp_path, PREFIX)] == [7]


def _rejected(tmp_path, monkeypatch, field):
    factory = Mock(side_effect=AssertionError("unexpected HTTP client"))
    monkeypatch.setattr(agent.httpx, "Client", factory)
    agent._set_agent_error("previous_error")
    assert _turn(tmp_path) == ""
    factory.assert_not_called()
    assert agent.last_agent_error().startswith("http_config_error:")
    assert field in agent.last_agent_error()
    assert "sensitive" not in agent.last_agent_error()


@pytest.mark.parametrize(
    "port", [None, True, False, 0, -1, 65536, "8080", "bad", 42.0, [], {}]
)
def test_invalid_port_prevents_client(tmp_path, isolated, port, monkeypatch):
    _write(isolated, _config(port, token="sensitive"))
    _rejected(tmp_path, monkeypatch, "gateway.port")


@pytest.mark.parametrize(
    ("value", "field"),
    [
        (None, "config"),
        ([], "config"),
        ("text", "config"),
        (1, "config"),
        ({}, "gateway"),
        ({"gateway": []}, "gateway"),
        ({"gateway": None}, "gateway"),
        ({"gateway": {"auth": {"token": "sensitive"}}}, "gateway.port"),
        ({"gateway": {"port": 1}}, "gateway.auth"),
        *[
            ({"gateway": {"port": 1, "auth": auth}}, "gateway.auth")
            for auth in (None, [], 1, "sensitive", {})
        ],
        *[
            (_config(token=token), "gateway.auth.token")
            for token in (None, 1, False, [], "", "  ", "sensitive\n", "中文")
        ],
    ],
)
def test_invalid_gateway_structure(
    tmp_path, isolated, monkeypatch, value, field, capsys
):
    _write(isolated, value)
    _rejected(tmp_path, monkeypatch, field)
    assert "sensitive" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "raw", [None, b"{", b"\xff", pytest.param(b"[" * 1200 + b"]" * 1200, id="too-deep")]
)
def test_unusable_gateway_config(tmp_path, isolated, monkeypatch, raw):
    if raw is None:
        isolated.unlink()
    else:
        isolated.write_bytes(raw)
    _rejected(tmp_path, monkeypatch, "config")


@pytest.mark.parametrize("port", [1, 65535])
def test_gateway_accepts_port_boundaries_and_timeout_only_client(
    tmp_path, isolated, monkeypatch, port
):
    _write(isolated, _config(port))
    real_client = httpx.Client
    fresh = tmp_path / "fresh.jsonl"

    def reply(request):
        assert request.url == httpx.URL(f"http://127.0.0.1:{port}/v1/chat/completions")
        fresh.write_bytes(b"answer")
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    def narrow(*, timeout):
        return real_client(
            timeout=timeout, transport=httpx.MockTransport(reply), trust_env=False
        )

    monkeypatch.setattr(agent.httpx, "Client", narrow)
    assert _turn(tmp_path) == str(fresh)
    assert agent.last_agent_error() == ""


def test_direct_client_does_not_reuse_a_stale_transcript(tmp_path, monkeypatch):
    (tmp_path / "old.jsonl").write_bytes(b"previous")
    real_client = httpx.Client

    def client(**kwargs):
        assert kwargs["trust_env"] is False
        return real_client(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(200, content=b"data: [DONE]\n\n")
            ),
            **kwargs,
        )

    monkeypatch.setattr(agent.httpx, "Client", client)
    assert _turn(tmp_path) == ""
    assert agent.last_agent_error() == "session_file_missing"


@pytest.mark.parametrize(
    "raw",
    [
        None,
        b"",
        b"{",
        b"\xff",
        b"[]",
        b"null",
        b"true",
        b"1",
        b'"text"',
        pytest.param(b"[" * 1200 + b"]" * 1200, id="too-deep"),
    ],
)
def test_unusable_session_index(tmp_path, raw):
    index = tmp_path / "sessions.json"
    if raw is None:
        index.mkdir()
    else:
        index.write_bytes(raw)
    snapshot = SessionSnapshot(tmp_path)
    assert agent._max_updated_at_for_prefix(str(tmp_path), PREFIX) == 0
    assert agent._find_new_session_by_timestamp(snapshot, PREFIX, 0) == ""


@pytest.mark.parametrize(
    "bad",
    [
        [],
        None,
        "wrong",
        3,
        {},
        {"sessionId": "bad"},
        *[
            {"sessionId": "bad", "updatedAt": ts}
            for ts in (
                None,
                True,
                False,
                "10",
                "bad",
                [],
                {},
                float("inf"),
                -float("inf"),
                float("nan"),
            )
        ],
    ],
)
def test_mixed_session_index_skips_unusable_entries(tmp_path, bad):
    session = tmp_path / "good.jsonl"
    index = tmp_path / "sessions.json"
    snapshot = SessionSnapshot(tmp_path)
    _write(
        index,
        {
            PREFIX + "bad": bad,
            PREFIX + "good": {"sessionId": "good", "updatedAt": 0.5},
            "agent:other:openai:turn": {"sessionId": "other", "updatedAt": 99},
        },
    )
    session.write_bytes(b"ok")
    (tmp_path / "bad.jsonl").write_bytes(b"bad")
    assert agent._max_updated_at_for_prefix(str(tmp_path), PREFIX) == 0.5
    assert agent._find_new_session_by_timestamp(snapshot, PREFIX, 0) == str(session)
    assert agent._find_new_session_by_timestamp(snapshot, PREFIX, 0.5) == ""


@pytest.mark.parametrize(
    "bad_id",
    [
        None,
        {},
        123,
        [],
        "",
        " ",
        "bad\x00id",
        "../bad",
        "sub/bad",
        "bad.trajectory",
        " good ",
        "C:bad",
    ],
)
def test_invalid_session_id_cannot_hide_updated_transcript(tmp_path, bad_id):
    snapshot = SessionSnapshot(tmp_path)
    _write(
        tmp_path / "sessions.json",
        {
            PREFIX + "good": {"sessionId": "good", "updatedAt": 3},
            PREFIX + "bad": {"sessionId": bad_id, "updatedAt": 4},
        },
    )
    (tmp_path / "good.jsonl").write_bytes(b"answer")
    assert agent._find_new_session_by_timestamp(snapshot, PREFIX, 1) == str(
        tmp_path / "good.jsonl"
    )


def test_latest_session_uses_exact_timestamps_and_agent_prefix(tmp_path):
    snapshot = SessionSnapshot(tmp_path)
    ts = 2**53
    _write(
        tmp_path / "sessions.json",
        {
            PREFIX + "first": {"sessionId": "first", "updatedAt": ts},
            PREFIX + "new": {"sessionId": "new", "updatedAt": ts + 1},
            PREFIX + "older": {"sessionId": "older", "updatedAt": 1},
            "agent:other:openai:new": {"sessionId": "other", "updatedAt": ts + 2},
        },
    )
    for name in ("first", "new", "older", "other"):
        (tmp_path / f"{name}.jsonl").write_bytes(b"answer")
    assert agent._max_updated_at_for_prefix(str(tmp_path), PREFIX) == ts + 1
    assert agent._find_new_session_by_timestamp(snapshot, PREFIX, ts) == str(
        tmp_path / "new.jsonl"
    )


def test_session_index_can_recover_during_polling(tmp_path, monkeypatch):
    index = tmp_path / "sessions.json"
    index.write_bytes(b"{")
    snapshot = SessionSnapshot(tmp_path)
    fresh = tmp_path / "fresh.jsonl"
    fresh.write_bytes(b"ok")

    def flush(_):
        _write(index, {PREFIX + "turn": {"sessionId": "fresh", "updatedAt": 3}})

    monkeypatch.setattr(agent.time, "sleep", flush)
    assert agent._find_new_session_by_timestamp(snapshot, PREFIX, 2) == str(fresh)


def test_corrupt_index_falls_back_to_changed_jsonl(tmp_path, monkeypatch):
    real_client = httpx.Client
    (tmp_path / "old.jsonl").write_bytes(b"old")
    (tmp_path / "sessions.json").write_bytes(b"\xff")
    fresh = tmp_path / "fresh.jsonl"

    def gateway(request):
        fresh.write_bytes(b"answer")
        return httpx.Response(200, content=b"data: [DONE]\n\n")

    monkeypatch.setattr(
        agent.httpx,
        "Client",
        lambda **kw: real_client(transport=httpx.MockTransport(gateway), **kw),
    )
    assert _turn(tmp_path) == str(fresh)
    assert agent.last_agent_error() == ""


def test_utf8_config_and_index_in_c_locale(tmp_path, isolated):
    _write(
        tmp_path / "sessions.json",
        {PREFIX + "old": {"updatedAt": 7, "sessionId": "old", "note": "原会话"}},
    )
    child = r"""
import json, sys, httpx
from pathlib import Path
from ce_runner import agent
root = Path.cwd()
# Some platforms use UTF-8 even with the C locale and PYTHONUTF8=0.
def check_encoding(path, *args, **kwargs):
    assert kwargs.get("encoding") in ("utf-8", "utf-8-sig"), path
    return open(path, *args, **kwargs)
agent.open = check_encoding
assert agent._max_updated_at_for_prefix(str(root), "agent:main:openai:") == 7
client = httpx.Client
def reply(request):
    assert request.headers["authorization"] == "Bearer offline"
    (root / "current.jsonl").write_bytes(b"answer")
    (root / "sessions.json").write_text(json.dumps({
        "agent:main:openai:turn": {"updatedAt": 8, "sessionId": "current", "note": "\u4e2d\u6587"}
    }, ensure_ascii=False), encoding="utf-8")
    return httpx.Response(200, content=b"data: [DONE]\n\n")
httpx.Client = lambda **kw: client(transport=httpx.MockTransport(reply), **kw)
agent.SessionSnapshot.latest = lambda self, *args: sys.exit("unexpected fallback")
result = agent._run_first_turn_via_api("describe", [], [], 30, None, str(root))
assert result == str(root / "current.jsonl"), agent.last_agent_error()
"""
    env = dict(
        os.environ,
        LC_ALL="C",
        LANG="C",
        PYTHONUTF8="0",
        PYTHONCOERCECLOCALE="0",
        HOME=str(tmp_path),
        OPENCLAW_CONFIG=str(isolated),
        OPENCLAW_SESSIONS_DIR=str(tmp_path),
        PYTHONPATH=str(Path(agent.__file__).resolve().parents[1]),
    )
    result = subprocess.run(
        [sys.executable, "-c", child],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        check=False,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr


def test_conflicting_changed_sessions_do_not_fall_back_to_latest(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(agent.time, "sleep", lambda _: None)
    snapshot = SessionSnapshot(tmp_path)
    first = tmp_path / "first.jsonl"
    second = tmp_path / "second.jsonl"
    first.write_text(
        json.dumps({"type": "session", "version": 3, "id": "first"}) + "\n"
    )
    second.write_text(
        json.dumps({"type": "session", "version": 3, "id": "second"}) + "\n"
    )
    os.utime(first, (1, 1))
    os.utime(second, (2, 2))
    assert agent._find_new_session_by_timestamp(snapshot, PREFIX, 0) == ""
    assert snapshot.latest() == ""


def test_custom_session_file_is_selected_by_header(tmp_path):
    snapshot = SessionSnapshot(tmp_path)
    custom = tmp_path / "custom.jsonl"
    custom.write_text(
        json.dumps({"type": "session", "version": 3, "id": "current"}) + "\n"
    )
    _write(
        tmp_path / "sessions.json",
        {PREFIX + "turn": {"sessionId": "current", "updatedAt": 42}},
    )
    assert agent._find_new_session_by_timestamp(snapshot, PREFIX, 0) == str(custom)
