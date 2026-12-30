#!/usr/bin/env python3
"""Regression tests for src/skillfs/scripts/container-peer-auth-probe.py."""

from __future__ import annotations

import argparse
import base64
import contextlib
import importlib.util
import io
import json
import time
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "scripts"
    / "container-peer-auth-probe.py"
)


def _load_module():
    spec = importlib.util.spec_from_file_location(
        "container_peer_auth_probe_mod", SCRIPT
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MOD = _load_module()
SECRET = bytes(range(32))
NONCE_ONE = bytes(range(32, 64))
NONCE_TWO = bytes(range(64, 96))


def _frame(payload):
    return json.dumps(payload, separators=(",", ":")).encode("utf-8") + b"\n"


def _challenge(nonce, *, auth_version="1", kind="auth.challenge", extra=None):
    payload = {
        "authVersion": auth_version,
        "type": kind,
        "nonce": base64.b64encode(nonce).decode("ascii"),
    }
    if extra:
        payload.update(extra)
    return _frame(payload)


def _proof_frame(kind, domain, nonce):
    proof = base64.b64encode(MOD.proof(SECRET, domain, nonce)).decode("ascii")
    return _frame({"authVersion": "1", "type": kind, "proof": proof})


class FakeConnection:
    def __init__(self, incoming=b""):
        self.incoming = bytearray(incoming)
        self.sent = bytearray()
        self.timeouts = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def settimeout(self, timeout):
        self.timeouts.append(timeout)

    def sendall(self, data):
        self.sent.extend(data)

    def recv(self, size):
        if not self.incoming:
            return b""
        chunk = bytes(self.incoming[:size])
        del self.incoming[:size]
        return chunk


class ContainerPeerAuthProbeTests(unittest.TestCase):
    def _run_replay(self, connections):
        arguments = argparse.Namespace(
            socket="/tmp/control.sock", secret="/tmp/secret", timeout=1.0
        )
        output = io.StringIO()
        with contextlib.ExitStack() as stack:
            connect_mock = stack.enter_context(
                mock.patch.object(MOD, "connect", side_effect=connections)
            )
            stack.enter_context(
                mock.patch.object(MOD, "load_secret", return_value=SECRET)
            )
            stack.enter_context(
                mock.patch.object(MOD.time, "sleep", return_value=None)
            )
            stack.enter_context(contextlib.redirect_stdout(output))
            MOD.command_replay(arguments)
        return output.getvalue(), connect_mock

    def _assert_replay_rejects(
        self, first, second=None, message="unexpected auth.challenge frame"
    ):
        connections = [FakeConnection(first)]
        if second is not None:
            connections.append(FakeConnection(second))
        with self.assertRaisesRegex(MOD.ProbeError, message):
            self._run_replay(connections)

    def test_replay_rejects_challenge_with_wrong_version(self):
        self._assert_replay_rejects(_challenge(NONCE_ONE, auth_version="2"))

    def test_replay_rejects_challenge_with_wrong_type(self):
        self._assert_replay_rejects(_challenge(NONCE_ONE, kind="auth.ok"))

    def test_replay_rejects_challenge_with_extra_field(self):
        self._assert_replay_rejects(_challenge(NONCE_ONE, extra={"extra": "1"}))

    def test_replay_rejects_challenge_without_nonce(self):
        self._assert_replay_rejects(
            _frame({"authVersion": "1", "type": "auth.challenge"})
        )

    def test_replay_rejects_malformed_second_challenge(self):
        self._assert_replay_rejects(
            _challenge(NONCE_ONE), _challenge(NONCE_TWO, auth_version="2")
        )

    def test_replay_rejects_reused_nonce(self):
        self._assert_replay_rejects(
            _challenge(NONCE_ONE),
            _challenge(NONCE_ONE),
            "server reused a challenge nonce",
        )

    def test_replay_rejects_server_data_after_stale_proof(self):
        second = _challenge(NONCE_TWO) + _proof_frame(
            "auth.ok", MOD.CONTROL_SERVER_DOMAIN, NONCE_TWO
        )
        self._assert_replay_rejects(
            _challenge(NONCE_ONE),
            second,
            "replayed proof unexpectedly received data",
        )

    def test_replay_accepts_fresh_challenge_and_rejection(self):
        first = FakeConnection(_challenge(NONCE_ONE))
        second = FakeConnection(_challenge(NONCE_TWO))
        output, connect_mock = self._run_replay([first, second])
        self.assertEqual(connect_mock.call_count, 2)
        self.assertIn(
            "PASS: fresh nonce observed and replayed proof rejected", output
        )
        sent = [
            json.loads(line) for line in bytes(second.sent).split(b"\n") if line
        ]
        self.assertEqual(
            [frame["type"] for frame in sent], ["auth.init", "auth.proof"]
        )
        self.assertEqual(
            base64.b64decode(sent[1]["proof"]),
            MOD.proof(SECRET, MOD.CONTROL_CLIENT_DOMAIN, NONCE_ONE),
        )

    def test_client_handshake_rejects_malformed_challenge(self):
        connection = FakeConnection(_challenge(NONCE_ONE, auth_version="2"))
        with self.assertRaisesRegex(
            MOD.ProbeError, "unexpected auth.challenge frame"
        ):
            MOD.client_handshake(connection, SECRET, 1.0)

    def test_client_handshake_accepts_valid_challenge(self):
        connection = FakeConnection(
            _challenge(NONCE_ONE)
            + _proof_frame("auth.ok", MOD.CONTROL_SERVER_DOMAIN, NONCE_ONE)
        )
        self.assertEqual(MOD.client_handshake(connection, SECRET, 1.0), NONCE_ONE)
        sent = [
            json.loads(line)
            for line in bytes(connection.sent).split(b"\n")
            if line
        ]
        self.assertEqual(
            [frame["type"] for frame in sent], ["auth.init", "auth.proof"]
        )
        self.assertEqual(
            base64.b64decode(sent[1]["proof"]),
            MOD.proof(SECRET, MOD.CONTROL_CLIENT_DOMAIN, NONCE_ONE),
        )

    def test_read_challenge_rejects_closed_connection(self):
        with self.assertRaisesRegex(MOD.ProbeError, "peer closed the connection"):
            MOD.read_challenge(FakeConnection(), time.monotonic() + 1.0)

    def test_read_challenge_rejects_oversized_frame(self):
        connection = FakeConnection(b"x" * (MOD.FRAME_LIMIT + 1) + b"\n")
        with self.assertRaisesRegex(
            MOD.ProbeError, "peer frame exceeds 4096 bytes"
        ):
            MOD.read_challenge(connection, time.monotonic() + 1.0)

    def test_read_challenge_rejects_wrong_nonce_size(self):
        with self.assertRaisesRegex(
            MOD.ProbeError, "non-canonical or incorrectly sized nonce"
        ):
            MOD.read_challenge(
                FakeConnection(_challenge(NONCE_ONE[:-1])),
                time.monotonic() + 1.0,
            )

    def test_read_challenge_returns_valid_nonce(self):
        connection = FakeConnection(_challenge(NONCE_ONE))
        self.assertEqual(
            MOD.read_challenge(connection, time.monotonic() + 1.0), NONCE_ONE
        )


if __name__ == "__main__":
    unittest.main()
