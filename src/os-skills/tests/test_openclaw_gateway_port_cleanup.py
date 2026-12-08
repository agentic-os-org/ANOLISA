"""Regression tests for clear_openclaw_gateway_port() error handling in install_openclaw.py."""

from __future__ import annotations

import importlib.util
import io
import sys
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "install-openclaw"
    / "scripts"
    / "install_openclaw.py"
)


def _load_module():
    spec = importlib.util.spec_from_file_location("install_openclaw_port_cleanup", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class ClearOpenClawGatewayPortTest(unittest.TestCase):
    def setUp(self) -> None:
        self.module = _load_module()
        self.args = types.SimpleNamespace(dry_run=False, gateway_port=18789)

    def test_permission_error_raises_clean_system_exit(self) -> None:
        with (
            mock.patch.object(self.module, "gateway_port_listeners", return_value=["4242"]),
            mock.patch.object(
                self.module,
                "process_command",
                return_value="openclaw-gateway --port 18789",
            ),
            mock.patch.object(
                self.module.os,
                "kill",
                side_effect=PermissionError(1, "Operation not permitted"),
            ),
            redirect_stdout(io.StringIO()),
        ):
            with self.assertRaises(SystemExit) as raised:
                self.module.clear_openclaw_gateway_port(self.args)

        message = str(raised.exception)
        self.assertIn("4242", message)
        self.assertIn("--gateway-port", message)


if __name__ == "__main__":
    unittest.main()
