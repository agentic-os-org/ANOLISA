"""Regression tests for truncated /stats HTTP responses in headroom_proxy."""

from __future__ import annotations

import io
from http.client import HTTPException, HTTPResponse
from unittest.mock import Mock, patch

from swe_runner.agents.openclaw import headroom_proxy


def test_fetch_proxy_counters_handles_incomplete_read() -> None:
    stream = io.BytesIO(b"HTTP/1.1 200 OK\r\nContent-Length: 9\r\n\r\n{}")
    sock = Mock()
    sock.makefile.return_value = stream
    response = HTTPResponse(sock)
    response.begin()

    with patch.object(headroom_proxy.urllib.request, "urlopen", return_value=response):
        snapshot = headroom_proxy.fetch_proxy_counters("http://fixture.invalid")

    assert snapshot["reachable"] is False
    assert snapshot["error"] == "IncompleteRead: IncompleteRead(2 bytes read, 7 more expected)"
    assert snapshot["requests_total"] is None
    assert response.closed
    assert stream.closed


def test_fetch_proxy_counters_preserves_http_exception_message() -> None:
    with patch.object(
        headroom_proxy.urllib.request, "urlopen", side_effect=HTTPException("bad response")
    ):
        snapshot = headroom_proxy.fetch_proxy_counters("http://fixture.invalid")

    assert snapshot["reachable"] is False
    assert snapshot["error"] == "HTTPException: bad response"
    assert snapshot["requests_total"] is None
