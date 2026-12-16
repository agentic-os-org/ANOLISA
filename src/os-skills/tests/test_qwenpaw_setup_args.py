#!/usr/bin/env python3
"""Check QwenPaw setup argument dispatch without installing anything."""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-qwenpaw/scripts/setup.sh"
REQUIRED = ("sk" + "-fixture", "example-id", "example-value")


@unittest.skipUnless(shutil.which("bash"), "bash is required")
class QwenPawSetupArgsTest(unittest.TestCase):
    def _setup(self, *args):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            # Only these stubs are reachable. Stop before the first install.
            for name, command in {
                "dirname": "echo .",
                "pip": "echo pip >> calls; exit 1",
                "curl": "exit 1",
                "sh": "exit 1",
            }.items():
                tool = root / name
                tool.write_text("#!/bin/sh\n" + command + "\n", encoding="utf-8")
                tool.chmod(0o755)
            result = subprocess.run(
                [shutil.which("bash"), str(SCRIPT), *args],
                cwd=root,
                env={"HOME": directory, "PATH": directory},
                capture_output=True,
                encoding="utf-8",
                timeout=10,
            )
            return result, (root / "calls").exists()

    def test_excess_argument_stops_before_install(self):
        result, called = self._setup(*REQUIRED, "model-a", "model-b")
        self.assertFalse(called)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("用法:", result.stdout + result.stderr)

    def test_missing_argument_still_shows_usage(self):
        result, called = self._setup(*REQUIRED[:2])
        self.assertFalse(called)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("用法:", result.stdout + result.stderr)

    def test_default_model_reaches_install(self):
        result, called = self._setup(*REQUIRED)
        self.assertTrue(called)
        self.assertIn("模型: qwen3-max", result.stdout)

    def test_explicit_model_reaches_install(self):
        result, called = self._setup(*REQUIRED, "model-a")
        self.assertTrue(called)
        self.assertIn("模型: model-a", result.stdout)


if __name__ == "__main__":
    unittest.main()
