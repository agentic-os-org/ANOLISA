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

"""Offline protocol, validation, and concurrency tests for AuditHTTPServer."""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
import yaml

from ce_runner import mcp_mock_services
from ce_runner.mcp_mock_services import AuditHTTPServer, MockServiceManager


def _write_task(tmp_path: Path, data: dict[str, object]) -> Path:
    path = tmp_path / "tasks" / "T001" / "task.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def _strict_loads(text: str) -> object:
    def _reject_constant(token: str) -> None:
        raise ValueError(f"Non-RFC8259 JSON constant: {token}")

    return json.loads(text, parse_constant=_reject_constant)


def _raw_http_exchange(port: int, payload: bytes) -> tuple[int, dict[str, str], bytes]:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(payload)
        chunks: list[bytes] = []
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
    raw = b"".join(chunks)
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.decode("iso-8859-1").split("\r\n")
    status_code = int(lines[0].split(" ", 2)[1])
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return status_code, headers, body


def test_ephemeral_port_updates_self_port_and_stderr(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    task = _write_task(tmp_path, {"task_id": "T1", "services": []})
    mgr = MockServiceManager(task)
    server = AuditHTTPServer(mgr, port=0)
    assert server.port == 0

    server.start()
    try:
        assert server.server is not None
        assert server.port > 0
        assert server.port == server.server.server_port
        err = capsys.readouterr().err
        assert f"http://127.0.0.1:{server.port}" in err
        assert "127.0.0.1:0" not in err

        with httpx.Client(timeout=5, trust_env=False) as client:
            resp = client.get(f"http://127.0.0.1:{server.port}/health")
        assert resp.status_code == 200
        assert _strict_loads(resp.text) == {"status": "ok"}
    finally:
        server.stop()


@pytest.mark.parametrize(
    "bad_port", [-1, -100, 65536, 70000, True, False, "17090", 17090.5, None]
)
def test_audit_http_server_rejects_invalid_ports(
    tmp_path: Path, bad_port: object
) -> None:
    task = _write_task(tmp_path, {"task_id": "T1", "services": []})
    mgr = MockServiceManager(task)
    with pytest.raises(ValueError, match="port"):
        AuditHTTPServer(mgr, port=bad_port)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_cli_port", ["-1", "65536", "99999", "abc", "17.5", ""])
def test_main_rejects_invalid_http_port_before_starting_services(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    bad_cli_port: str,
) -> None:
    task = _write_task(tmp_path, {"task_id": "T1", "services": []})
    started = MagicMock(side_effect=AssertionError("services must not start"))
    monkeypatch.setattr(MockServiceManager, "start_all", started)
    monkeypatch.setattr(
        mcp_mock_services.sys,
        "argv",
        ["mcp_mock_services.py", "--task-yaml", str(task), "--http-port", bad_cli_port],
    )

    with pytest.raises(SystemExit) as exc:
        mcp_mock_services.main()
    assert exc.value.code == 2
    stderr = capsys.readouterr().err
    assert "--http-port" in stderr
    started.assert_not_called()


def test_double_start_raises_without_replacing_running_server(tmp_path: Path) -> None:
    task = _write_task(tmp_path, {"task_id": "T1", "services": []})
    mgr = MockServiceManager(task)
    server = AuditHTTPServer(mgr, port=0)

    server.start()
    try:
        orig_server = server.server
        orig_thread = server.thread
        orig_port = server.port

        with pytest.raises(RuntimeError, match="already running"):
            server.start()

        assert server.server is orig_server
        assert server.thread is orig_thread
        assert server.port == orig_port

        with httpx.Client(timeout=5, trust_env=False) as client:
            assert client.get(f"http://127.0.0.1:{orig_port}/health").status_code == 200
    finally:
        server.stop()

    assert server.server is None
    assert server.thread is None


def test_responses_emit_exact_content_length_for_utf8_and_all_routes(
    tmp_path: Path,
) -> None:
    task = _write_task(
        tmp_path,
        {
            "task_id": "T1",
            "services": [{"name": "rss", "port": 9109, "command": "python s.py"}],
        },
    )
    mgr = MockServiceManager(task)
    mgr._audit_log.append(
        {
            "tool": "rss_list",
            "url": "http://127.0.0.1:9109/rss/list",
            "request": {"query": "中文搜索"},
            "response": {"summary": "结果 ✓"},
            "timestamp": 1700000000.0,
        }
    )

    server = AuditHTTPServer(mgr, port=0)
    server.start()
    try:
        base = f"http://127.0.0.1:{server.port}"
        with httpx.Client(timeout=5, trust_env=False) as client:
            responses = [
                client.get(f"{base}/health"),
                client.get(f"{base}/audit"),
                client.get(f"{base}/rss/audit"),
                client.get(f"{base}/unknown/route"),
                client.post(f"{base}/missing/reset", json={"reason": "test"}),
                client.post(f"{base}/reset", json={"reason": "中文"}),
            ]
        for resp in responses:
            assert "content-length" in resp.headers
            assert int(resp.headers["content-length"]) == len(resp.content)
            _strict_loads(resp.text)
    finally:
        server.stop()


def test_non_finite_floats_are_sanitized_to_strict_rfc8259_json(tmp_path: Path) -> None:
    task = _write_task(
        tmp_path,
        {
            "task_id": "T1",
            "services": [{"name": "metrics", "port": 9110, "command": "python s.py"}],
        },
    )
    mgr = MockServiceManager(task)
    mgr._audit_log.append(
        {
            "tool": "metrics_report",
            "url": "http://127.0.0.1:9110/metrics/report",
            "request": {
                "bad_nan": float("nan"),
                "nested": [float("inf"), float("-inf"), 3.5, True],
            },
            "response": {
                "score": float("nan"),
                "bounds": (float("-inf"), 0.0, float("inf")),
                "ok": True,
            },
            "timestamp": 1700000000.0,
        }
    )

    server = AuditHTTPServer(mgr, port=0)
    server.start()
    try:
        base = f"http://127.0.0.1:{server.port}"
        with httpx.Client(timeout=5, trust_env=False) as client:
            resp = client.get(f"{base}/audit")
            svc_resp = client.get(f"{base}/metrics/audit")

        for r in (resp, svc_resp):
            assert r.status_code == 200
            assert int(r.headers["content-length"]) == len(r.content)
            assert b"NaN" not in r.content
            assert b"Infinity" not in r.content

        parsed = _strict_loads(resp.text)
        assert isinstance(parsed, dict)
        call_entry = parsed["metrics"]["calls"][0]
        assert call_entry["request_body"] == {
            "bad_nan": None,
            "nested": [None, None, 3.5, True],
        }
        assert call_entry["response_body"] == {
            "score": None,
            "bounds": [None, 0.0, None],
            "ok": True,
        }
    finally:
        server.stop()


@pytest.mark.parametrize("kind", ["unserializable", "cycle"])
def test_unserializable_or_cyclic_audit_payload_returns_safe_500_json(
    tmp_path: Path, kind: str
) -> None:
    task = _write_task(
        tmp_path,
        {
            "task_id": "T1",
            "services": [{"name": "svc", "port": 9111, "command": "python s.py"}],
        },
    )
    mgr = MockServiceManager(task)
    if kind == "unserializable":
        bad_payload: object = {"raw": object()}
    else:
        cyclic: dict[str, object] = {}
        cyclic["self"] = cyclic
        bad_payload = cyclic
    mgr._audit_log.append(
        {
            "tool": "svc_call",
            "url": "http://127.0.0.1:9111/svc/call",
            "request": {},
            "response": bad_payload,
            "timestamp": 1700000000.0,
        }
    )

    server = AuditHTTPServer(mgr, port=0)
    server.start()
    try:
        with httpx.Client(timeout=5, trust_env=False) as client:
            resp = client.get(f"http://127.0.0.1:{server.port}/audit")
        assert resp.status_code == 500
        assert int(resp.headers["content-length"]) == len(resp.content)
        body = _strict_loads(resp.text)
        assert isinstance(body, dict) and "error" in body
    finally:
        server.stop()


def test_post_drains_large_and_chunked_bodies_and_guards_bad_headers(
    tmp_path: Path,
) -> None:
    task = _write_task(
        tmp_path,
        {
            "task_id": "T1",
            "services": [{"name": "svc", "port": 9112, "command": "python s.py"}],
        },
    )
    mgr = MockServiceManager(task)
    entry = {
        "tool": "svc_call",
        "url": "http://127.0.0.1:9112/svc/call",
        "request": {},
        "response": {},
        "timestamp": 1700000000.0,
    }
    mgr._audit_log.append(dict(entry))

    server = AuditHTTPServer(mgr, port=0)
    server.start()
    try:
        port = server.port
        base = f"http://127.0.0.1:{port}"

        # Oversized Content-Length must be rejected with 413 without resetting state.
        oversized = (
            b"POST /reset HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Content-Length: 99999999\r\n"
            b"Connection: close\r\n\r\n"
        )
        status, headers, body = _raw_http_exchange(port, oversized)
        assert status == 413
        assert int(headers["content-length"]) == len(body)
        assert "error" in _strict_loads(body.decode("utf-8"))  # type: ignore[operator]
        assert len(mgr.audit_log) == 1

        # Invalid Content-Length must be rejected with 400 without resetting state.
        for bad_len in (b"not-a-number", b"-5"):
            bad_req = (
                b"POST /reset HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"Content-Length: " + bad_len + b"\r\n"
                b"Connection: close\r\n\r\n"
            )
            status, headers, body = _raw_http_exchange(port, bad_req)
            assert status == 400
            assert int(headers["content-length"]) == len(body)
            assert len(mgr.audit_log) == 1

        # Large valid JSON POST body is drained cleanly without TCP RST.
        with httpx.Client(timeout=5, trust_env=False) as client:
            resp = client.post(f"{base}/reset", json={"blob": "a" * 131072})
        assert resp.status_code == 200
        assert _strict_loads(resp.text) == {"status": "reset"}
        assert mgr.audit_log == []

        # Chunked POST body is also drained cleanly without TCP RST.
        mgr._audit_log.append(dict(entry))
        chunked_req = (
            b"POST /reset HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Transfer-Encoding: chunked\r\n"
            b"Connection: close\r\n\r\n"
            b"2\r\n{}\r\n0\r\n\r\n"
        )
        status, headers, body = _raw_http_exchange(port, chunked_req)
        assert status == 200
        assert int(headers["content-length"]) == len(body)
        assert _strict_loads(body.decode("utf-8")) == {"status": "reset"}
        assert mgr.audit_log == []
    finally:
        server.stop()


def test_concurrent_audit_writes_reads_and_resets_use_audit_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = _write_task(
        tmp_path,
        {
            "task_id": "T1",
            "services": [{"name": "svc", "port": 9113, "command": "python s.py"}],
            "tools": [{"name": "ping"}],
            "tool_endpoints": [
                {"tool_name": "ping", "url": "http://127.0.0.1:9113/ping", "method": "POST"}
            ],
        },
    )
    mgr = MockServiceManager(task)
    assert isinstance(mgr._audit_lock, type(threading.RLock()))

    class FastAsyncClient:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        async def __aenter__(self) -> FastAsyncClient:
            return self

        async def __aexit__(self, *args: object) -> bool:
            return False

        async def request(
            self, method: str, url: str, params: object = None, json: object = None
        ) -> SimpleNamespace:
            return SimpleNamespace(
                status_code=200,
                content=b'{"ok": true}',
                text='{"ok": true}',
                json=lambda: {"ok": True},
            )

    monkeypatch.setattr(mcp_mock_services.httpx, "AsyncClient", FastAsyncClient)

    server = AuditHTTPServer(mgr, port=0)
    server.start()
    errors: list[BaseException] = []
    stop_event = threading.Event()

    def writer() -> None:
        try:
            loop = asyncio.new_event_loop()
            try:
                for i in range(40):
                    text, status = loop.run_until_complete(mgr._call_tool("ping", seq=i))
                    assert status == 200
                    assert _strict_loads(text) == {"ok": True}
            finally:
                loop.close()
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    def reader() -> None:
        try:
            with httpx.Client(timeout=5, trust_env=False) as client:
                while not stop_event.is_set():
                    resp = client.get(f"http://127.0.0.1:{server.port}/audit")
                    assert resp.status_code == 200
                    assert int(resp.headers["content-length"]) == len(resp.content)
                    data = _strict_loads(resp.text)
                    assert isinstance(data, dict)
                    _ = mgr.audit_log
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    def resetter() -> None:
        try:
            with httpx.Client(timeout=5, trust_env=False) as client:
                for _ in range(8):
                    resp = client.post(f"http://127.0.0.1:{server.port}/reset", json={})
                    assert resp.status_code == 200
                    time.sleep(0.002)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    try:
        t_writers = [threading.Thread(target=writer) for _ in range(2)]
        t_reader = threading.Thread(target=reader)
        t_resetter = threading.Thread(target=resetter)
        t_reader.start()
        for t in t_writers:
            t.start()
        t_resetter.start()
        for t in t_writers:
            t.join(timeout=10)
        t_resetter.join(timeout=10)
        stop_event.set()
        t_reader.join(timeout=10)
    finally:
        server.stop()

    assert errors == []
