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

"""Gateway configuration and direct loopback requests without a live gateway."""

from __future__ import annotations

import json
import socket
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ce_runner import infra


@pytest.fixture
def restart(monkeypatch):
    """Keep gateway commands and waits local to this module's tests."""
    command = Mock(return_value=SimpleNamespace(returncode=0))
    monkeypatch.setattr(infra, "_gateway_env", lambda *_a, **_kw: {})
    monkeypatch.setattr(infra, "_check_user_bus", Mock())
    monkeypatch.setattr(infra, "subprocess", SimpleNamespace(run=command))
    monkeypatch.setattr(infra, "time", SimpleNamespace(sleep=Mock()))
    return command


@pytest.fixture(params=["HTTP_PROXY", "ALL_PROXY"])
def loopback(request, monkeypatch):
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            received.append(("GET", self.path))
            self.send_response(200)
            self.end_headers()

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            received.append(("POST", self.path, json.loads(body)))
            self.send_response(204)
            self.end_headers()

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        with socket.socket() as dead:
            dead.bind(("127.0.0.1", 0))
            proxy = f"http://127.0.0.1:{dead.getsockname()[1]}"
        # _common clears proxy variables at import. A caller can set them again.
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
            value = proxy if key in (request.param, "HTTPS_PROXY") else ""
            monkeypatch.setenv(key, value)
            monkeypatch.setenv(key.lower(), value)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield server.server_port, received
        finally:
            server.shutdown()
            thread.join()


def test_check_gateway_bypasses_proxy(tmp_path, loopback):
    port, received = loopback
    path = tmp_path / "openclaw.json"
    path.write_text(
        json.dumps({"gateway": {"port": port}, "note": "中文"}, ensure_ascii=False),
        encoding="utf-8",
    )
    assert infra.check_gateway(str(path)) == port
    assert received == [("GET", "/health")]


def test_check_gateway_accepts_bom_prefixed_config(tmp_path, loopback):
    port, received = loopback
    path = tmp_path / "openclaw.json"
    path.write_bytes(
        b"\xef\xbb\xbf"
        + json.dumps({"gateway": {"port": port}}).encode("utf-8")
    )
    assert infra.check_gateway(str(path)) == port
    assert received == [("GET", "/health")]


def test_restart_gateway_accepts_bom_prefixed_config(tmp_path, loopback, restart):
    port, received = loopback
    path = tmp_path / "openclaw.json"
    path.write_bytes(
        b"\xef\xbb\xbf"
        + json.dumps({"gateway": {"mode": "local"}}).encode("utf-8")
    )
    assert infra.restart_gateway(str(path), port) is True
    assert received == [("GET", "/health")]


def test_restart_poll_bypasses_proxy(tmp_path, loopback, restart):
    port, received = loopback
    path = tmp_path / "openclaw.json"
    path.write_text('{"gateway":{"mode":"local"},"note":"中文"}', encoding="utf-8")
    assert infra.restart_gateway(str(path), port) is True
    assert received == [("GET", "/health")]
    restart.assert_called_once()


def test_fallback_reset_bypasses_proxy(loopback, monkeypatch):
    port, received = loopback
    monkeypatch.setattr(infra, "RESET_PATHS", {port: "/gmail/reset"})
    infra.reset_services()
    assert received == [("POST", "/gmail/reset", {})]


BAD_PORTS = [True, False, 0, -1, 65536, 70000, 1.5, "18789", "bad", None, [], {}]
INVALID_CONFIGS = [
    b"\xff",
    b"{",
    b"[]",
    b"[1,2]",
    b"null",
    b"1",
    b'"text"',
    b'{"gateway":[]}',
    b'{"gateway":null}',
    b'{"gateway":false}',
    b'{"gateway":"local"}',
    *(json.dumps({"gateway": {"port": p}}).encode() for p in BAD_PORTS),
    b'{"gateway":{"mode":"local","port":false}}',
]


@pytest.mark.parametrize("content", [*INVALID_CONFIGS, b"{}", b'{"gateway":{}}', None])
def test_bad_config_skips_health_request(tmp_path, monkeypatch, content):
    path = tmp_path / "openclaw.json"
    if content is not None:
        path.write_bytes(content)
    get = Mock()
    log = Mock()
    monkeypatch.setattr(infra.httpx, "get", get)
    monkeypatch.setattr(infra, "log", log)
    assert infra.check_gateway(str(path)) == 0
    get.assert_not_called()
    assert "gateway" in log.call_args.args[0].lower()


@pytest.mark.parametrize("port", [1, 65535])
def test_check_reads_utf8_and_accepts_port_limits(tmp_path, monkeypatch, port):
    path = tmp_path / "openclaw.json"
    path.write_text(
        json.dumps({"gateway": {"port": port}, "note": "中文"}, ensure_ascii=False),
        encoding="utf-8",
    )

    def ascii_default(name, *, encoding="ascii"):
        return open(name, encoding=encoding)

    monkeypatch.setattr(infra, "open", ascii_default, raising=False)
    get = Mock(return_value=SimpleNamespace(status_code=200))
    monkeypatch.setattr(infra.httpx, "get", get)
    assert infra.check_gateway(str(path)) == port
    assert get.call_args.args == (f"http://127.0.0.1:{port}/health",)


def test_unreadable_config_skips_probe(tmp_path, monkeypatch):
    get = Mock()
    monkeypatch.setattr(infra.httpx, "get", get)
    assert infra.check_gateway(str(tmp_path)) == 0
    get.assert_not_called()


def test_non_200_is_not_healthy(tmp_path, monkeypatch):
    path = tmp_path / "openclaw.json"
    path.write_text('{"gateway":{"port":18789}}', encoding="utf-8")
    get = Mock(return_value=SimpleNamespace(status_code=503))
    monkeypatch.setattr(infra.httpx, "get", get)
    assert infra.check_gateway(str(path)) == 0
    get.assert_called_once()


@pytest.mark.parametrize(
    ("content", "port"),
    [(raw, 18789) for raw in INVALID_CONFIGS]
    + [(b'{"gateway":{"port":18789}}', p) for p in BAD_PORTS],
)
def test_invalid_restart_has_no_side_effects(
    tmp_path, monkeypatch, restart, content, port
):
    path = tmp_path / "openclaw.json"
    path.write_bytes(content)
    write = Mock()
    get = Mock(return_value=SimpleNamespace(status_code=200))
    monkeypatch.setattr(infra, "atomic_write_config", write)
    monkeypatch.setattr(infra.httpx, "get", get)
    with pytest.raises(ValueError):
        infra.restart_gateway(str(path), port)
    infra._check_user_bus.assert_not_called()
    write.assert_not_called()
    restart.assert_not_called()
    get.assert_not_called()
    assert path.read_bytes() == content


@pytest.mark.parametrize("config", [{}, {"gateway": {}}])
def test_restart_allows_omitted_gateway_or_port(tmp_path, monkeypatch, restart, config):
    path = tmp_path / "openclaw.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    get = Mock(return_value=SimpleNamespace(status_code=200))
    monkeypatch.setattr(infra.httpx, "get", get)
    assert infra.restart_gateway(str(path), 18789) is True
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "gateway": {"mode": "local"}
    }
    restart.assert_called_once()
    assert get.call_args.args == ("http://127.0.0.1:18789/health",)


def test_restart_revalidates_the_config_loaded_for_update(
    tmp_path, monkeypatch, restart
):
    path = tmp_path / "openclaw.json"
    path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(
        infra, "load_config_for_update", lambda _: {"gateway": {"port": True}}
    )
    get = Mock(return_value=SimpleNamespace(status_code=200))
    monkeypatch.setattr(infra.httpx, "get", get)
    with pytest.raises(ValueError, match=r"gateway\.port"):
        infra.restart_gateway(str(path), 18789)
    assert path.read_text(encoding="utf-8") == "{}"
    restart.assert_not_called()
    get.assert_not_called()
