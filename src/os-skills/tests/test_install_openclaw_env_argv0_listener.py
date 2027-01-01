# SPDX-License-Identifier: Apache-2.0
"""Regression tests for env -a/--argv0 handling in is_openclaw_listener_command."""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "ai" / "install-openclaw" / "scripts" / "install_openclaw.py"


class TestEnvArgv0Listener(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location("install_openclaw_argv0", SCRIPT)
        cls.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.mod)

    def test_recognizes_openclaw_after_env_argv0(self) -> None:
        for cmd in (
            "env --argv0 custom node /usr/local/bin/openclaw.mjs",
            "env -a custom node /usr/local/bin/openclaw.mjs",
            "env -a custom openclaw gateway",
            "env --argv0=custom node /usr/local/bin/openclaw.mjs",
        ):
            with self.subTest(cmd=cmd):
                self.assertTrue(self.mod.is_openclaw_listener_command(cmd))

    def test_ignores_non_openclaw_after_env_argv0(self) -> None:
        self.assertFalse(self.mod.is_openclaw_listener_command("env --argv0 openclaw python3 app.py"))


if __name__ == "__main__":
    unittest.main()
