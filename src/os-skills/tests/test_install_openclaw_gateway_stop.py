# SPDX-License-Identifier: Apache-2.0
"""Verify clear_openclaw_gateway_port fails if stale OpenClaw listeners survive SIGTERM."""

import importlib.util
import signal
import socket
import subprocess
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-openclaw/scripts/install_openclaw.py"
SPEC = importlib.util.spec_from_file_location("install_openclaw_gateway_stop", SCRIPT)
INSTALLER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(INSTALLER)


class GatewayStopTests(unittest.TestCase):
    def _args(self, port):
        return SimpleNamespace(
            gateway_port=port,
            dry_run=False,
            gateway_status_timeout=1,
            gateway_ready_timeout=2,
        )

    def test_sigterm_ignoring_listener_raises_system_exit(self):
        code = (
            "import signal, socket, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "s = socket.socket()\n"
            "s.bind(('127.0.0.1', 0))\n"
            "s.listen(1)\n"
            "print(s.getsockname()[1], flush=True)\n"
            "time.sleep(30)\n"
        )
        proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
        try:
            port = int(proc.stdout.readline().strip())
            args = self._args(port)
            with (
                mock.patch.object(INSTALLER, "gateway_port_listeners", return_value=[str(proc.pid)]),
                mock.patch.object(INSTALLER, "process_command", return_value="openclaw gateway"),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    INSTALLER.clear_openclaw_gateway_port(args)
                self.assertIn(str(proc.pid), str(ctx.exception))
        finally:
            proc.kill()
            proc.wait(timeout=5)

    def test_exiting_listener_clears_without_error(self):
        code = (
            "import socket, time\n"
            "s = socket.socket()\n"
            "s.bind(('127.0.0.1', 0))\n"
            "s.listen(1)\n"
            "print(s.getsockname()[1], flush=True)\n"
            "time.sleep(30)\n"
        )
        proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
        try:
            port = int(proc.stdout.readline().strip())
            args = self._args(port)
            calls = [[str(proc.pid)], []]
            with (
                mock.patch.object(INSTALLER, "gateway_port_listeners", side_effect=lambda _a: calls.pop(0) if calls else []),
                mock.patch.object(INSTALLER, "process_command", return_value="openclaw gateway"),
            ):
                INSTALLER.clear_openclaw_gateway_port(args)
            proc.wait(timeout=5)
            self.assertIsNotNone(proc.returncode)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

    def test_dry_run_skips_listener_stop(self):
        args = SimpleNamespace(gateway_port=18789, dry_run=True, gateway_status_timeout=1)
        with mock.patch.object(INSTALLER, "gateway_port_listeners") as gpl:
            INSTALLER.clear_openclaw_gateway_port(args)
            gpl.assert_not_called()


if __name__ == "__main__":
    unittest.main()
