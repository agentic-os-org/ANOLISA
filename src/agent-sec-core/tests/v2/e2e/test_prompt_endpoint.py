"""A running V2 daemon must honor the calling CLI's model endpoint per request."""

import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import pytest

ENDPOINT = "AGENT_SEC_MODEL_SERVICE_BASE_URL"
MODEL = "modelscope.cn/ANOLISA/Qwen3Guard-Gen-0.6B-GGUF"


@pytest.mark.parametrize(
    "url", ["http://remote.invalid", "http://localhost@remote.invalid/"]
)
def test_invalid_endpoint_rejects_scan_and_warmup(daemon, monkeypatch, url):
    monkeypatch.setenv(ENDPOINT, url)
    scan = daemon.cli("scan-prompt", "--mode", "standard", "--text", "hello")
    assert scan.returncode == 1
    result = json.loads(scan.stdout)
    assert result["verdict"] == "error"
    assert "remote.invalid" in result["summary"]
    assert result["layers_failed"] == []

    probe = daemon.cli("scan-prompt", "warmup", "--mode", "strict")
    assert probe.returncode == 1
    assert "remote.invalid" in probe.stderr
    fast = daemon.request("scan-prompt", "--mode", "fast", "--text", "hello")
    assert fast["verdict"] == "pass"


def test_loopback_override_is_request_local(daemon, monkeypatch):
    calls = []

    class ModelHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            calls.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"models": [{"name": MODEL}]}).encode())

        def do_POST(self):
            calls.append(self.path)
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"message":{"content":"Safety: Safe"}}')

    args = ("scan-prompt", "--mode", "standard", "--model", MODEL, "--text", "hello")
    monkeypatch.delenv(ENDPOINT, raising=False)
    # Prime the daemon's ordinary cache against the fixture's unreachable port.
    assert daemon.request(*args)["degraded"] is True
    with HTTPServer(("127.0.0.1", 0), ModelHandler) as service:
        thread = Thread(target=service.serve_forever, daemon=True)
        thread.start()
        try:
            monkeypatch.setenv(ENDPOINT, f"http://127.0.0.1:{service.server_port}")
            probe = daemon.cli("scan-prompt", "warmup", "--model", MODEL)
            assert probe.returncode == 0, probe.stderr
            assert daemon.request(*args)["degraded"] is False
            monkeypatch.delenv(ENDPOINT)
            assert daemon.request(*args)["degraded"] is True
            assert calls == ["/api/tags", "/api/chat"]
        finally:
            service.shutdown()
            thread.join()
