#!/usr/bin/env python3
"""Regression tests for pre-flight transport and URL validation in install_openclaw.py.

Covers failures that previously escaped `preflight_model_call()` as raw
tracebacks or bypassed HTTP-only validation:
1. A server closing the connection before sending a status line
   (`http.client.RemoteDisconnected`).
2. A server returning a malformed non-HTTP status line
   (`http.client.BadStatusLine`).
3. Malformed `--base-url` values (missing scheme, invalid IPv6 literal, or
   non-numeric port) raising `ValueError` or `http.client.InvalidURL`.
4. Non-HTTP(S) schemes such as `file://` or `ftp://` (including an existing
   local file at `<dir>/v1/messages` that `urllib.request.urlopen` would
   otherwise read and treat as a passing pre-flight check).
5. An `HTTPError` whose response body fails mid-read (`IncompleteRead` /
   `OSError`) still reporting the HTTP status code and actionable hint.
"""

from __future__ import annotations

import argparse
import contextlib
import http.client
import importlib.util
import io
import os
import socket
import sys
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

# Keep bytecode disabled while importing the skill script so no __pycache__
# directory is created under src/os-skills/.
sys.dont_write_bytecode = True

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "install-openclaw"
    / "scripts"
    / "install_openclaw.py"
)

PROXY_ENV_KEYS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)


def _load_installer():
    spec = importlib.util.spec_from_file_location(
        "install_openclaw_preflight_errors", SCRIPT
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _metadata(base_url: str) -> dict[str, str]:
    return {
        "api": "anthropic-messages",
        "base_url": base_url,
        "model_id": "qwen3.6-plus",
        "api_key": "sk-test-placeholder",
        "billing": "payg",
        "api_key_url": "https://example.invalid/key",
        "model_catalog_url": "https://example.invalid/models",
    }


def _serve_raw_once(
    response_bytes: bytes | None, request_lines: list[bytes] | None = None
) -> tuple[int, threading.Thread]:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]

    def worker() -> None:
        try:
            listener.settimeout(5.0)
            conn, _ = listener.accept()
            with conn:
                conn.settimeout(2.0)
                try:
                    # Headers and the POST body may arrive separately. Closing with
                    # unread bytes can reset the connection before the client reads.
                    with conn.makefile("rb") as stream:
                        line = stream.readline()
                        headers = http.client.parse_headers(stream)
                        stream.read(int(headers.get("Content-Length", "0")))
                        if request_lines is not None:
                            request_lines.append(line)
                except OSError:
                    pass
                if response_bytes is not None:
                    conn.sendall(response_bytes)
        finally:
            listener.close()

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    return port, thread


class OpenClawPreflightErrorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.installer = _load_installer()

    def _clean_proxy_env(self) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if k not in PROXY_ENV_KEYS}
        env["NO_PROXY"] = "127.0.0.1,localhost"
        return env

    def _run_preflight(self, base_url: str) -> tuple[SystemExit | None, str]:
        args = argparse.Namespace(skip_preflight=False, preflight_timeout=5)
        buf = io.StringIO()
        caught: SystemExit | None = None
        with (
            mock.patch.dict(os.environ, self._clean_proxy_env(), clear=True),
            contextlib.redirect_stdout(buf),
        ):
            try:
                self.installer.preflight_model_call(args, _metadata(base_url))
            except SystemExit as exc:
                caught = exc
        return caught, buf.getvalue()

    def test_preflight_appends_messages_to_the_path_only(self) -> None:
        cases = (
            ("/apps/anthropic", "/apps/anthropic/v1/messages"),
            ("/proxy/?region=sg", "/proxy/v1/messages?region=sg"),
            ("/v1?tag=a%2Fb&tag=b/", "/v1/messages?tag=a%2Fb&tag=b/"),
            ("/v1/messages/?route=1#docs", "/v1/messages?route=1"),
            ("/proxy?next=/v1/messages", "/proxy/v1/messages?next=/v1/messages"),
            ("#overview", "/v1/messages"),
        )
        for suffix, expected in cases:
            with self.subTest(suffix=suffix):
                lines: list[bytes] = []
                port, thread = _serve_raw_once(
                    b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}", lines
                )
                try:
                    caught, _ = self._run_preflight(f"http://127.0.0.1:{port}{suffix}")
                finally:
                    thread.join(timeout=5)
                self.assertIsNone(caught)
                self.assertEqual(len(lines), 1)
                self.assertEqual(lines[0].split()[:2], [b"POST", expected.encode()])

    def test_remote_disconnect_exits_cleanly_without_traceback(self) -> None:
        port, thread = _serve_raw_once(None)
        try:
            caught, _ = self._run_preflight(f"http://127.0.0.1:{port}/apps/anthropic")
        finally:
            thread.join(timeout=5)

        self.assertIsNotNone(caught)
        msg = str(caught)
        self.assertIn("Model pre-flight check failed before writing OpenClaw config.", msg)
        self.assertIn(f"http://127.0.0.1:{port}/apps/anthropic/v1/messages", msg)
        self.assertIn("--skip-preflight", msg)

    def test_malformed_http_status_line_exits_cleanly(self) -> None:
        port, thread = _serve_raw_once(b"X-Not-HTTP\r\n\r\n")
        try:
            caught, _ = self._run_preflight(f"http://127.0.0.1:{port}/apps/anthropic")
        finally:
            thread.join(timeout=5)

        self.assertIsNotNone(caught)
        msg = str(caught)
        self.assertIn("Model pre-flight check failed before writing OpenClaw config.", msg)
        self.assertIn("error:", msg)

    def test_malformed_base_urls_exit_cleanly(self) -> None:
        cases = (
            "example.com/apps/anthropic",
            "http://127.0.0.1:notaport/apps/anthropic",
            "http://[::1/apps/anthropic",
            "http:///apps/anthropic",
        )
        for base_url in cases:
            with self.subTest(base_url=base_url):
                caught, _ = self._run_preflight(base_url)
                self.assertIsNotNone(caught)
                msg = str(caught)
                self.assertIn(
                    "Model pre-flight check failed before writing OpenClaw config.",
                    msg,
                )
                self.assertIn("--skip-preflight", msg)

    def test_non_http_schemes_are_rejected_before_urlopen(self) -> None:
        with tempfile.TemporaryDirectory(prefix="openclaw-preflight-file-") as td:
            root = Path(td)
            local_target = root / "v1" / "messages"
            local_target.parent.mkdir(parents=True)
            local_target.write_text('{"ok": true}\n', encoding="utf-8")

            for base_url in (root.as_uri(), "ftp://127.0.0.1/apps/anthropic"):
                with self.subTest(base_url=base_url):
                    with mock.patch.object(
                        self.installer.urllib.request.OpenerDirector,
                        "open",
                        side_effect=AssertionError("urlopen must not be called"),
                    ):
                        caught, _ = self._run_preflight(base_url)
                    self.assertIsNotNone(caught)
                    msg = str(caught)
                    self.assertIn("http:// or https://", msg)

    def test_http_error_bounds_body_and_closes_response(self) -> None:
        limit = self.installer.PREFLIGHT_REPLY_LIMIT
        url = "https://example.invalid"
        # A truncated prefix can still be valid JSON. Only trust a complete body.
        payload = b'{"error":{"message":"quota exceeded"}}'.ljust(limit)
        for body in (payload, payload + b" "):
            with self.subTest(size=len(body)):
                stream = io.BytesIO(body)
                error = urllib.error.HTTPError(url, 429, "Busy", None, stream)
                with (
                    mock.patch.object(error, "read", wraps=error.read) as read,
                    mock.patch.object(
                        self.installer.urllib.request.OpenerDirector,
                        "open",
                        side_effect=error,
                    ),
                ):
                    caught, _ = self._run_preflight(url)

                read.assert_called_once_with(limit + 1)
                self.assertTrue(stream.closed)
                self.assertIn("HTTP 429", str(caught))
                self.assertIn("retry later", str(caught))
                if len(body) == limit:
                    self.assertIn("provider message: quota exceeded", str(caught))
                else:
                    self.assertNotIn("provider message:", str(caught))

    def test_http_error_limits_structured_provider_message(self) -> None:
        message = "é" * 500
        body = ('{"message":"' + message + 'extra"}').encode("utf-8")
        url = "https://example.invalid"
        error = urllib.error.HTTPError(url, 400, "Bad Request", None, io.BytesIO(body))
        with mock.patch.object(
            self.installer.urllib.request.OpenerDirector, "open", side_effect=error
        ):
            caught, _ = self._run_preflight(url)

        self.assertIn("HTTP 400", str(caught))
        self.assertIn(f"provider message: {message}\n", str(caught))

    def test_http_error_omits_body_when_connection_ends_early(self) -> None:
        port, thread = _serve_raw_once(
            b"HTTP/1.1 429 Too Many Requests\r\nContent-Length: 100\r\n\r\n"
            b'{"message":"partial'
        )
        try:
            caught, _ = self._run_preflight(f"http://127.0.0.1:{port}")
        finally:
            thread.join(timeout=5)

        self.assertIn("HTTP 429", str(caught))
        self.assertIn("retry later", str(caught))
        self.assertNotIn("provider message:", str(caught))

    def test_http_error_with_unreadable_body_still_reports_status_and_hint(self) -> None:
        class BrokenHttpError(urllib.error.HTTPError):
            def read(self, amt=None):
                raise http.client.IncompleteRead(b'{"error":')

        fake_err = BrokenHttpError(
            "https://example.invalid/apps/anthropic/v1/messages",
            401,
            "Unauthorized",
            hdrs=None,
            fp=None,
        )
        with mock.patch.object(
            self.installer.urllib.request.OpenerDirector, "open", side_effect=fake_err
        ):
            caught, _ = self._run_preflight("https://example.invalid/apps/anthropic")

        self.assertIsNotNone(caught)
        msg = str(caught)
        self.assertIn("HTTP 401", msg)
        self.assertIn("Authentication failed.", msg)
        self.assertTrue(fake_err.closed)

    def test_valid_http_200_endpoint_succeeds(self) -> None:
        port, thread = _serve_raw_once(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{}"
        )
        try:
            caught, out = self._run_preflight(f"http://127.0.0.1:{port}/apps/anthropic")
        finally:
            thread.join(timeout=5)

        self.assertIsNone(caught)
        self.assertIn("[OK] API key, baseUrl, and model id accepted by endpoint", out)

    def test_preflight_receives_trimmed_model_id_and_rejects_bad_ids_first(self) -> None:
        captured: list[bytes] = []

        def _fake_urlopen(_self, request, timeout=None):
            captured.append(request.data)
            return io.BytesIO(b"{}")

        good_argv = ["install_openclaw.py", "--api-key", "sk-test-placeholder", "--base-url", "https://example.invalid/apps/anthropic", "--provider-id", "  bailian  ", "--model-id", "  bailian/ qwen3.6-plus  "]
        with mock.patch.object(sys, "argv", good_argv):
            args = self.installer.parse_args()
        _, metadata = self.installer.build_config(args)
        with mock.patch.dict(os.environ, self._clean_proxy_env(), clear=True):
            with mock.patch.object(self.installer.urllib.request.OpenerDirector, "open", _fake_urlopen):
                with contextlib.redirect_stdout(io.StringIO()):
                    self.installer.preflight_model_call(args, metadata)
        self.assertEqual(len(captured), 1)
        self.assertIn(b'"model": "qwen3.6-plus"', captured[0])

        for flag, value in (
            ("--provider-id", "   "),
            ("--provider-id", "bailian/bad"),
            ("--model-id", "bailian/   "),
            ("--extra-model", ""),
        ):
            with self.subTest(flag=flag, value=value):
                bad_argv = ["install_openclaw.py", "--api-key", "sk-test-placeholder", flag, value]
                with mock.patch.object(sys, "argv", bad_argv):
                    with mock.patch.object(self.installer, "dependency_precheck"):
                        with mock.patch.object(self.installer.urllib.request.OpenerDirector, "open", side_effect=AssertionError("urlopen must not be called")):
                            with self.assertRaises(SystemExit) as ctx:
                                self.installer.main()
                self.assertIn(flag, str(ctx.exception))

    def test_preflight_refuses_redirects_without_forwarding_api_key(self) -> None:
        for status in (301, 302, 303, 307, 308):
            with self.subTest(status=status):
                target_hits: list[bytes] = []
                target = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                target.bind(("127.0.0.1", 0))
                target.listen(1)
                target.settimeout(0.3)
                target_port = target.getsockname()[1]

                def target_worker() -> None:
                    try:
                        conn, _ = target.accept()
                    except socket.timeout:
                        return
                    except OSError:
                        return
                    with conn:
                        try:
                            target_hits.append(conn.recv(4096))
                            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")
                        except OSError:
                            pass

                target_thread = threading.Thread(target=target_worker, daemon=True)
                target_thread.start()
                redirect_response = (
                    f"HTTP/1.1 {status} Redirect\r\n"
                    f"Location: http://127.0.0.1:{target_port}/capture\r\n"
                    "Content-Length: 0\r\n\r\n"
                ).encode("ascii")
                origin_port, origin_thread = _serve_raw_once(redirect_response)
                try:
                    caught, _ = self._run_preflight(
                        f"http://127.0.0.1:{origin_port}/apps/anthropic"
                    )
                finally:
                    origin_thread.join(timeout=5)
                    target_thread.join(timeout=5)
                    target.close()

                self.assertEqual(target_hits, [], f"HTTP {status} must not follow redirect")
                self.assertIsNotNone(caught)
                msg = str(caught)
                self.assertIn(f"HTTP {status}", msg)
                self.assertIn("refuses to follow redirects", msg)
                self.assertIn("x-api-key", msg)


if __name__ == "__main__":
    unittest.main()
