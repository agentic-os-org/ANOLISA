"""Validate daemon client timeouts before any socket is opened."""

from unittest.mock import patch

import pytest

# isort: split
from agent_sec_cli.daemon.client import DaemonClient
from agent_sec_cli.daemon.protocol import MAX_TIMEOUT_MS


@pytest.mark.parametrize("value", [0, -1, True, "5000", 5.0, MAX_TIMEOUT_MS + 1])
def test_invalid_constructor_timeout_rejected(value):
    with pytest.raises(ValueError, match="timeout_ms"):
        DaemonClient(socket_path="/tmp/daemon.sock", timeout_ms=value)


@pytest.mark.parametrize("value", [0, -1, True, "5000", 5.0, MAX_TIMEOUT_MS + 1])
def test_invalid_override_rejected_before_socket(value):
    client = DaemonClient(socket_path="/tmp/daemon.sock")
    with patch(
        "socket.socket", side_effect=AssertionError("socket opened")
    ) as create_socket:
        with pytest.raises(ValueError, match="timeout_ms"):
            client.call("daemon.health", trace_context={}, timeout_ms=value)
        create_socket.assert_not_called()


@pytest.mark.parametrize("value", [1, MAX_TIMEOUT_MS])
def test_valid_timeout_passed_to_request_and_transport(value):
    client = DaemonClient(socket_path="/tmp/daemon.sock", timeout_ms=value)
    with patch.object(client, "_send_request") as send_request:
        client.call("daemon.health", trace_context={})
        request, timeout = send_request.call_args.args
        assert request.timeout_ms == value
        assert timeout == value


def test_valid_override_replaces_default():
    client = DaemonClient(socket_path="/tmp/daemon.sock", timeout_ms=5000)
    with patch.object(client, "_send_request") as send_request:
        client.call("daemon.health", trace_context={}, timeout_ms=MAX_TIMEOUT_MS)
        request, timeout = send_request.call_args.args
        assert request.timeout_ms == MAX_TIMEOUT_MS
        assert timeout == MAX_TIMEOUT_MS
