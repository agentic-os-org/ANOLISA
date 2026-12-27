# SPDX-License-Identifier: Apache-2.0
"""Verify start_gateway fails cleanly when wait_gateway_ready times out."""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import io
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "install-openclaw"
    / "scripts"
    / "install_openclaw.py"
)


def _load_installer():
    spec = importlib.util.spec_from_file_location("install_openclaw_gw_ready_fail", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _make_args(**overrides):
    defaults = {
        "config": "~/.openclaw/openclaw.json",
        "doctor_fix": False,
        "dry_run": False,
        "gateway_command_timeout": 1,
        "gateway_port": 18789,
        "gateway_ready_timeout": 0,
        "gateway_status_timeout": 1,
        "gateway_log": "/tmp/openclaw-gateway.log",
        "skip_gateway_write_check": True,
    }
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


class OpenClawGatewayReadyFailureTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load_installer()

    def test_wait_gateway_ready_returns_false_on_timeout(self) -> None:
        args = _make_args(gateway_ready_timeout=0)
        buf = io.StringIO()
        with (
            mock.patch.object(
                self.mod,
                "run_command",
                return_value=subprocess.CompletedProcess(["openclaw"], 1, "", ""),
            ),
            mock.patch.object(self.mod, "print_gateway_logs"),
            contextlib.redirect_stdout(buf),
        ):
            ready = self.mod.wait_gateway_ready(args)
        self.assertIs(ready, False)

    def test_wait_gateway_ready_returns_true_on_dry_run_and_listening_socket(self) -> None:
        self.assertIs(self.mod.wait_gateway_ready(_make_args(dry_run=True)), True)

        fake_conn = mock.MagicMock()
        fake_conn.__enter__.return_value = fake_conn
        fake_conn.__exit__.return_value = False
        buf = io.StringIO()
        with (
            mock.patch.object(self.mod.socket, "create_connection", return_value=fake_conn),
            contextlib.redirect_stdout(buf),
        ):
            ready = self.mod.wait_gateway_ready(_make_args(gateway_ready_timeout=5))
        self.assertIs(ready, True)
        self.assertIn("Gateway port is listening.", buf.getvalue())

    def test_wait_gateway_ready_retries_during_a_short_wait(self) -> None:
        args = _make_args(gateway_ready_timeout=1, gateway_status_timeout=8)
        now = 0.0

        def sleep(delay):
            nonlocal now
            self.assertGreater(delay, 0)
            now += delay

        def connect(address, timeout):
            self.assertGreater(timeout, 0)
            self.assertLessEqual(timeout, 1 - now)
            if now < 0.15:
                raise ConnectionRefusedError("starting")
            return contextlib.nullcontext()

        with (
            mock.patch.object(self.mod, "time") as clock,
            mock.patch.object(self.mod.socket, "create_connection", side_effect=connect),
            mock.patch.object(self.mod, "run_command") as status,
            mock.patch.object(self.mod, "print_gateway_logs") as logs,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            clock.monotonic.side_effect = lambda: now
            clock.sleep.side_effect = sleep
            self.assertTrue(self.mod.wait_gateway_ready(args))

        self.assertLess(now, 1)
        status.assert_not_called()
        logs.assert_not_called()

    def test_wait_gateway_ready_limits_sleep_after_a_slow_attempt(self) -> None:
        args = _make_args(gateway_ready_timeout=1, gateway_status_timeout=8)
        buf = io.StringIO()
        with (
            mock.patch.object(self.mod, "time") as clock,
            mock.patch.object(
                self.mod.socket, "create_connection", side_effect=OSError("still starting")
            ) as connect,
            mock.patch.object(
                self.mod,
                "run_command",
                return_value=subprocess.CompletedProcess(["openclaw"], 1, "not running", ""),
            ) as status,
            mock.patch.object(self.mod, "print_gateway_logs") as logs,
            contextlib.redirect_stdout(buf),
        ):
            clock.monotonic.side_effect = [0.0, 0.75, 0.9375, 1.0]
            self.assertFalse(self.mod.wait_gateway_ready(args))

        connect.assert_called_once_with(("127.0.0.1", args.gateway_port), timeout=0.25)
        clock.sleep.assert_called_once_with(0.0625)
        status.assert_called_once()
        logs.assert_called_once_with(args)
        self.assertIn("still starting", buf.getvalue())
        self.assertIn("not running", buf.getvalue())

    def test_start_gateway_raises_system_exit_when_gateway_never_listens(self) -> None:
        args = _make_args(
            gateway_port=18789,
            gateway_ready_timeout=0,
            skip_gateway_write_check=True,
        )
        write_scope_called = False

        def fake_write_scope(_args):
            nonlocal write_scope_called
            write_scope_called = True

        buf = io.StringIO()
        with (
            mock.patch.object(self.mod, "openclaw_env", return_value={}),
            mock.patch.object(
                self.mod,
                "run_command",
                return_value=subprocess.CompletedProcess(["openclaw"], 0, "", ""),
            ),
            mock.patch.object(self.mod, "clear_openclaw_gateway_port"),
            mock.patch.object(self.mod, "print_gateway_logs"),
            mock.patch.object(self.mod, "ensure_gateway_write_scope", side_effect=fake_write_scope),
            contextlib.redirect_stdout(buf),
        ):
            with self.assertRaisesRegex(SystemExit, "18789"):
                self.mod.start_gateway(args)

        self.assertFalse(
            write_scope_called,
            "ensure_gateway_write_scope must not run when the gateway port is not listening",
        )

    def test_gateway_check_env_rejects_invalid_config_paths_before_spawning_commands(self) -> None:
        cases = (
            ("", "empty or whitespace-only"),
            ("   ", "empty or whitespace-only"),
            ("/tmp/openclaw-cfgdir/", "not a directory"),
            ("/tmp/openclaw-\x00bad/openclaw.json", "NUL bytes"),
            ("..", "not a directory"),
        )
        for bad_config, expected_fragment in cases:
            with self.subTest(bad_config=bad_config):
                with self.assertRaises(SystemExit) as raised:
                    self.mod.gateway_check_env(_make_args(config=bad_config))
                self.assertIn("Invalid --config path", str(raised.exception))
                self.assertIn(expected_fragment, str(raised.exception))


if __name__ == "__main__":
    unittest.main()
