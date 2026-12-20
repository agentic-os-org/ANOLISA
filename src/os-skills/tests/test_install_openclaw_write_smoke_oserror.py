# SPDX-License-Identifier: Apache-2.0
"""Verify run_gateway_write_smoke handles missing or non-executable openclaw."""

from __future__ import annotations

import argparse
import importlib.util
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
    spec = importlib.util.spec_from_file_location("install_openclaw_smoke_oserror", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _make_args():
    return argparse.Namespace(
        config="",
        gateway_port=18789,
    )


class OpenClawWriteSmokeOSErrorTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load_installer()

    def test_missing_openclaw_returns_failed_completed_process(self) -> None:
        with mock.patch.object(
            self.mod, "run_command", side_effect=FileNotFoundError("openclaw not found")
        ):
            result = self.mod.run_gateway_write_smoke(_make_args(), timeout=5)
        self.assertEqual(result.returncode, 127)
        self.assertEqual(result.stdout, "")
        self.assertIn("openclaw agent smoke test unavailable", result.stderr)
        self.assertIn("openclaw not found", result.stderr)
        self.assertFalse(self.mod.gateway_smoke_succeeded(result))

    def test_non_executable_openclaw_returns_failed_completed_process(self) -> None:
        with mock.patch.object(
            self.mod, "run_command", side_effect=PermissionError("permission denied")
        ):
            result = self.mod.run_gateway_write_smoke(_make_args(), timeout=5)
        self.assertEqual(result.returncode, 127)
        self.assertIn("permission denied", result.stderr)
        self.assertFalse(self.mod.gateway_smoke_succeeded(result))


if __name__ == "__main__":
    unittest.main()
