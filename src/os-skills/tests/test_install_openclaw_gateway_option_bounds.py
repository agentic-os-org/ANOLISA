#!/usr/bin/env python3
"""Regression tests for OpenClaw gateway option bounds.

Verifies that `parse_args()` rejects out-of-range `--gateway-port` values,
negative `--gateway-ready-timeout` values, and non-positive gateway/preflight
timeouts before any config or Gateway work starts, and that
`wait_gateway_ready()` clamps its TCP probe timeout to at least one second.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.dont_write_bytecode = True
SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai/install-openclaw/scripts/install_openclaw.py"
)


def _load_installer():
    spec = importlib.util.spec_from_file_location("install_openclaw_gateway_bounds", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class TestOpenClawGatewayOptionBounds(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.ioc = _load_installer()

    def _parse_args(self, *extra_argv: str):
        argv = ["install_openclaw.py", *extra_argv]
        with patch.object(sys, "argv", argv), patch.dict(os.environ, {}, clear=True):
            return self.ioc.parse_args()

    def _parse_error(self, *extra_argv: str) -> str:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as raised:
            self._parse_args(*extra_argv)
        self.assertEqual(raised.exception.code, 2)
        return stderr.getvalue()

    def test_defaults_and_boundary_values_are_accepted(self) -> None:
        defaults = self._parse_args()
        self.assertEqual(defaults.gateway_port, 18789)
        self.assertEqual(defaults.gateway_command_timeout, 30)
        self.assertEqual(defaults.gateway_ready_timeout, 30)
        self.assertEqual(defaults.gateway_status_timeout, 8)
        self.assertEqual(defaults.gateway_write_check_timeout, 60)
        self.assertEqual(defaults.preflight_timeout, 20)

        lower = self._parse_args(
            "--gateway-port", "1",
            "--gateway-command-timeout", "1",
            "--gateway-ready-timeout", "0",
            "--gateway-status-timeout", "1",
            "--gateway-write-check-timeout", "1",
            "--preflight-timeout", "1",
        )
        self.assertEqual(lower.gateway_port, 1)
        self.assertEqual(lower.gateway_ready_timeout, 0)
        self.assertEqual(lower.gateway_command_timeout, 1)
        self.assertEqual(lower.gateway_status_timeout, 1)
        self.assertEqual(lower.gateway_write_check_timeout, 1)
        self.assertEqual(lower.preflight_timeout, 1)
        self.assertEqual(self._parse_args("--gateway-port", "65535").gateway_port, 65535)

    def test_out_of_range_gateway_port_is_rejected(self) -> None:
        for bad_port in ("0", "-1", "65536", "70000"):
            with self.subTest(port=bad_port):
                self.assertIn(
                    f"--gateway-port must be between 1 and 65535, got {bad_port}",
                    self._parse_error("--gateway-port", bad_port),
                )

    def test_negative_gateway_ready_timeout_is_rejected(self) -> None:
        self.assertIn(
            "--gateway-ready-timeout must be 0 or greater, got -1",
            self._parse_error("--gateway-ready-timeout", "-1"),
        )

    def test_non_positive_gateway_and_preflight_timeouts_are_rejected(self) -> None:
        for flag in (
            "--gateway-command-timeout",
            "--gateway-status-timeout",
            "--gateway-write-check-timeout",
            "--preflight-timeout",
        ):
            for bad_value in ("0", "-1", "-30"):
                with self.subTest(flag=flag, value=bad_value):
                    self.assertIn(
                        f"{flag} must be a positive integer, got {bad_value}",
                        self._parse_error(flag, bad_value),
                    )

    def test_main_stops_at_parse_args_before_any_install_work(self) -> None:
        for extra in (("--gateway-port", "70000"), ("--gateway-status-timeout", "-1")):
            with (
                self.subTest(extra=extra),
                patch.object(self.ioc, "dependency_precheck") as precheck,
                contextlib.redirect_stderr(io.StringIO()),
                patch.object(sys, "argv", ["install_openclaw.py", *extra]),
                self.assertRaises(SystemExit) as raised,
            ):
                self.ioc.main()
            self.assertEqual(raised.exception.code, 2)
            precheck.assert_not_called()

    def test_cli_exits_with_usage_error_before_doing_work(self) -> None:
        for extra in (("--gateway-port", "70000"), ("--gateway-status-timeout", "-1")):
            with self.subTest(extra=extra):
                result = subprocess.run(
                    [sys.executable, "-B", str(SCRIPT), *extra],
                    env={"PATH": os.defpath, "PYTHONUTF8": "1"},
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=30,
                )
                self.assertEqual(result.returncode, 2)
                self.assertIn("usage: install_openclaw.py", result.stderr)
                self.assertNotIn("Dependency precheck", result.stdout)

    def test_wait_gateway_ready_clamps_probe_timeout_to_at_least_one_second(self) -> None:
        for status_timeout, expected in ((-1, 1), (0, 1), (0.5, 1), (1, 1), (2, 2), (8, 2)):
            with self.subTest(status_timeout=status_timeout):
                args = SimpleNamespace(
                    dry_run=False,
                    gateway_ready_timeout=10,
                    gateway_port=18789,
                    gateway_status_timeout=status_timeout,
                )
                seen = []

                def fake_create_connection(address, timeout=None):
                    seen.append((address, timeout))  # noqa: B023 - per-iteration recorder
                    return contextlib.nullcontext()

                with (
                    patch.object(self.ioc.socket, "create_connection", side_effect=fake_create_connection),
                    patch.object(self.ioc.time, "monotonic", side_effect=[0.0, 1.0]),
                    contextlib.redirect_stdout(io.StringIO()),
                ):
                    self.assertTrue(self.ioc.wait_gateway_ready(args))
                self.assertEqual(seen, [(("127.0.0.1", 18789), expected)])


if __name__ == "__main__":
    raise SystemExit(unittest.main())
