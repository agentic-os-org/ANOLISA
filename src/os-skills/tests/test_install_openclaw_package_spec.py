#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Validate --openclaw-package before passing it to `npm install -g`."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-openclaw/scripts/install_openclaw.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("install_openclaw_package_spec", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class OpenClawPackageSpecTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = _load_module()

    def parse_args(self, value: str):
        with patch.object(sys, "argv", ["install_openclaw.py", f"--openclaw-package={value}"]):
            return self.module.parse_args()

    def test_ordinary_package_specs_are_accepted_and_trimmed(self) -> None:
        for value, expected in (
            ("openclaw@latest", "openclaw@latest"),
            ("@scope/openclaw@2.0.0", "@scope/openclaw@2.0.0"),
            ("file:./pkg", "file:./pkg"),
            ("https://example.invalid/openclaw-1.0.0.tgz", "https://example.invalid/openclaw-1.0.0.tgz"),
            ("  openclaw@latest  ", "openclaw@latest"),
        ):
            with self.subTest(value=value):
                self.assertEqual(self.parse_args(value).openclaw_package, expected)

    def test_invalid_package_specs_are_rejected_by_parse_args(self) -> None:
        cases = (
            ("", "empty or whitespace-only"),
            ("   \t\n", "empty or whitespace-only"),
            ("--prefix=/tmp/x", "must not start with '-'"),
            ("-openclaw", "must not start with '-'"),
            ("  -openclaw", "must not start with '-'"),
            ("openclaw latest", "whitespace or control characters"),
            ("openclaw\tlatest", "whitespace or control characters"),
            ("openclaw\nlatest", "whitespace or control characters"),
            ("openclaw\u00a0latest", "whitespace or control characters"),
            ("openclaw\x01latest", "whitespace or control characters"),
            ("openclaw\x7flatest", "whitespace or control characters"),
            ("openclaw\x85latest", "whitespace or control characters"),
        )
        for value, expected in cases:
            with self.subTest(value=value):
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as raised:
                    self.parse_args(value)
                self.assertEqual(raised.exception.code, 2)
                message = stderr.getvalue()
                self.assertIn("--openclaw-package", message)
                self.assertIn(expected, message)

    def test_cli_rejects_option_like_package_before_writing_config(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "openclaw.json"
            result = subprocess.run(
                [
                    sys.executable, "-B", str(SCRIPT),
                    "--config", str(config),
                    "--api-key", "placeholder-key",
                    "--skip-preflight",
                    "--skip-install-openclaw",
                    "--skip-gateway",
                    "--openclaw-package=--prefix=/tmp/x",
                ],
                env={"HOME": str(root), "PATH": os.defpath, "PYTHONUTF8": "1"},
                capture_output=True,
                check=False,
                encoding="utf-8",
                timeout=30,
            )
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("--openclaw-package", result.stderr)
            self.assertIn("must not start with '-'", result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            self.assertFalse(config.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
