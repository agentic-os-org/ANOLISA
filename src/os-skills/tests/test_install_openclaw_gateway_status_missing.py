"""Regression tests for missing/unexecutable openclaw during wait_gateway_ready diagnostics.

When the gateway port times out in `wait_gateway_ready()`, it runs
`openclaw gateway status --deep` before calling `print_gateway_logs(args)`.
Previously it only caught `subprocess.TimeoutExpired`, so a `FileNotFoundError`
or `OSError` (for example, when `openclaw` is missing or not executable) raised
an unhandled traceback and skipped the fallback gateway log output.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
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
    spec = importlib.util.spec_from_file_location(
        "install_openclaw_gateway_status_missing", SCRIPT
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class TestWaitGatewayReadyStatusErrors(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.ioc = _load_installer()

    def _make_args(self) -> SimpleNamespace:
        return SimpleNamespace(
            dry_run=False,
            gateway_ready_timeout=0,
            gateway_status_timeout=1,
            gateway_port=18789,
            config="/tmp/openclaw.json",
            gateway_log="/tmp/openclaw-gateway.log",
        )

    def test_missing_openclaw_falls_through_to_gateway_logs(self) -> None:
        args = self._make_args()
        buf = io.StringIO()
        with (
            mock.patch.object(
                self.ioc, "run_command", side_effect=FileNotFoundError("openclaw")
            ),
            mock.patch.object(self.ioc, "print_gateway_logs") as mock_logs,
            contextlib.redirect_stdout(buf),
        ):
            self.ioc.wait_gateway_ready(args)

        mock_logs.assert_called_once_with(args)
        self.assertIn("unavailable", buf.getvalue())

    def test_non_executable_openclaw_falls_through_to_gateway_logs(self) -> None:
        args = self._make_args()
        buf = io.StringIO()
        with (
            mock.patch.object(
                self.ioc, "run_command", side_effect=PermissionError("Permission denied")
            ),
            mock.patch.object(self.ioc, "print_gateway_logs") as mock_logs,
            contextlib.redirect_stdout(buf),
        ):
            self.ioc.wait_gateway_ready(args)

        mock_logs.assert_called_once_with(args)
        self.assertIn("unavailable", buf.getvalue())

    def test_timeout_still_reports_timeout_and_logs(self) -> None:
        args = self._make_args()
        buf = io.StringIO()
        with (
            mock.patch.object(
                self.ioc,
                "run_command",
                side_effect=subprocess.TimeoutExpired(["openclaw"], 1),
            ),
            mock.patch.object(self.ioc, "print_gateway_logs") as mock_logs,
            contextlib.redirect_stdout(buf),
        ):
            self.ioc.wait_gateway_ready(args)

        mock_logs.assert_called_once_with(args)
        self.assertIn("timed out", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
