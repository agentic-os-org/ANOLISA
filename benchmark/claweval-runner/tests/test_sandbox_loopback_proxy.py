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

"""Loopback sandbox probes must ignore ambient HTTP proxy settings."""

from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Self
from unittest.mock import patch

import httpx
import pytest
import yaml
from ce_runner import mcp_mock_services, mcp_sandbox_tools, sandbox, sandbox_helpers

_PROXY_ENV = {
    "HTTP_PROXY": "http://127.0.0.1:9",
    "http_proxy": "http://127.0.0.1:9",
    "HTTPS_PROXY": "http://127.0.0.1:9",
    "https_proxy": "http://127.0.0.1:9",
    "ALL_PROXY": "http://127.0.0.1:9",
    "all_proxy": "http://127.0.0.1:9",
    "NO_PROXY": "",
    "no_proxy": "",
}


class _SandboxServer:
    def __init__(self) -> None:
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self._reply(200, {"status": "ok"})

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(length) if length else b""
                if self.path.startswith("/exec"):
                    self._reply(
                        200,
                        {"stdout": "ok\n", "stderr": "", "exit_code": 0},
                    )
                elif self.path.startswith("/read"):
                    self._reply(200, {"content": "hello", "encoding": "utf-8"})
                elif self.path.startswith("/glob"):
                    self._reply(200, {"files": []})
                elif self.path.startswith(("/contacts/search", "/lookup")):
                    body = json.loads(raw) if raw else {}
                    self._reply(
                        200,
                        {"path": self.path, "body": body, "health": self.headers.get("X-Health-Check")},
                    )
                else:
                    self._reply(404, {"error": "not found"})

            def _reply(self, status: int, payload: dict[str, object]) -> None:
                data = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, format: str, *args: object) -> None:
                pass

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._httpd.server_address[1]}"

    def __enter__(self) -> Self:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)


def _set_proxy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key, value in _PROXY_ENV.items():
        monkeypatch.setenv(key, value)


def test_loopback_sandbox_probes_bypass_ambient_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_proxy_env(monkeypatch)
    with _SandboxServer() as server:
        sandbox_helpers._wait_healthy(f"{server.url}/health", timeout=1.5)
        sandbox_helpers._probe_exec(server.url, max_attempts=1)


def test_collect_env_snapshot_bypasses_ambient_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_proxy_env(monkeypatch)
    with _SandboxServer() as server:
        snapshot = sandbox.collect_env_snapshot(
            server.url,
            {
                "env_snapshot_commands": ["echo hi"],
                "env_snapshot_files": ["/tmp/a.txt"],
            },
        )

    assert snapshot["cmd:echo hi"] == {
        "stdout": "ok\n",
        "stderr": "",
        "exit_code": 0,
    }
    assert snapshot["file:/tmp/a.txt"] == {
        "content": "hello",
        "encoding": "utf-8",
    }


def _write_lookup_task(tmp_path: Path, url: str) -> Path:
    task_yaml = tmp_path / "tasks" / "T001" / "task.yaml"
    task_yaml.parent.mkdir(parents=True, exist_ok=True)
    task_yaml.write_text(
        yaml.safe_dump({
            "task_id": "T001",
            "tools": [{"name": "lookup"}],
            "tool_endpoints": [{"tool_name": "lookup", "url": url}],
        }),
        encoding="utf-8",
    )
    return task_yaml


def test_mcp_bridges_and_probes_bypass_ambient_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_proxy_env(monkeypatch)
    with _SandboxServer() as server:
        reply = json.loads(
            mcp_sandbox_tools._call_container(server.url, "Bash", {"command": "echo ok"})
        )
        assert reply == {"stdout": "ok\n", "stderr": "", "exit_code": 0}

        assert mcp_mock_services._probe_health(f"{server.url}/health", "GET", 2).status_code == 200
        probe = mcp_mock_services._probe_health(f"{server.url}/contacts/search", "POST", 2)
        assert probe.status_code == 200
        assert probe.json() == {
            "path": "/contacts/search",
            "body": {"query": "__ce_health_check__"},
            "health": "1",
        }

        manager = mcp_mock_services.MockServiceManager(
            _write_lookup_task(tmp_path, f"{server.url}/lookup")
        )
        tool_reply = json.loads(asyncio.run(manager.call_tool("lookup", q="ping")))
        assert tool_reply == {"path": "/lookup", "body": {"q": "ping"}, "health": None}


def test_non_loopback_mcp_urls_keep_trust_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_sync, seen_async = [], []
    real_client, real_async = httpx.Client, httpx.AsyncClient
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json={"ok": True}))

    monkeypatch.setattr(
        mcp_sandbox_tools.httpx,
        "Client",
        lambda **kw: (seen_sync.append(kw["trust_env"]), real_client(transport=transport, **kw))[1],
    )
    assert json.loads(
        mcp_sandbox_tools._call_container("http://sandbox.internal:8080", "Read", {})
    ) == {"ok": True}
    assert seen_sync == [True]

    manager = mcp_mock_services.MockServiceManager(
        _write_lookup_task(tmp_path, "https://api.example.test/lookup")
    )
    monkeypatch.setattr(
        mcp_mock_services.httpx,
        "AsyncClient",
        lambda **kw: (seen_async.append(kw["trust_env"]), real_async(transport=transport, **kw))[1],
    )
    assert json.loads(asyncio.run(manager.call_tool("lookup"))) == {"ok": True}
    assert seen_async == [True]

    with patch("ce_runner.mcp_mock_services.httpx.get") as mock_get:
        mcp_mock_services._probe_health("https://api.example.test/health", "GET", 2)
    mock_get.assert_called_once_with("https://api.example.test/health", timeout=2, trust_env=True)
