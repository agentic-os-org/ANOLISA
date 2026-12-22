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

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Self

import pytest
from ce_runner import sandbox, sandbox_helpers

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
                if length:
                    self.rfile.read(length)
                if self.path.startswith("/exec"):
                    self._reply(
                        200,
                        {"stdout": "ok\n", "stderr": "", "exit_code": 0},
                    )
                elif self.path.startswith("/read"):
                    self._reply(200, {"content": "hello", "encoding": "utf-8"})
                elif self.path.startswith("/glob"):
                    self._reply(200, {"files": []})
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
