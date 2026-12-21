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


def _make_args(config: str = "~/.openclaw/openclaw.json"):
    return argparse.Namespace(
        config=config,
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

    def test_invalid_config_path_fails_before_running_gateway_write_smoke(self) -> None:
        cases = (
            ("", "empty or whitespace-only"),
            ("\t\n ", "empty or whitespace-only"),
            ("/tmp/openclaw-smoke-dir/", "not a directory"),
            ("/tmp/openclaw-smoke-\x00/openclaw.json", "NUL bytes"),
            (".", "not a directory"),
        )
        for bad_config, expected_fragment in cases:
            with self.subTest(bad_config=bad_config):
                with mock.patch.object(
                    self.mod,
                    "run_command",
                    side_effect=AssertionError("run_command must not run for invalid --config"),
                ):
                    with self.assertRaises(SystemExit) as raised:
                        self.mod.run_gateway_write_smoke(_make_args(config=bad_config), timeout=5)
                self.assertIn("Invalid --config path", str(raised.exception))
                self.assertIn(expected_fragment, str(raised.exception))


if __name__ == "__main__":
    unittest.main()
