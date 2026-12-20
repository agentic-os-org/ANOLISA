#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for OpenClaw installer concurrency limit validation (#13665).

``install_openclaw.py`` previously accepted zero and negative integers for
``--max-concurrent`` and ``--subagent-max-concurrent`` and wrote those invalid
limits into ``agents.defaults.maxConcurrent`` and
``agents.defaults.subagents.maxConcurrent``. These tests verify that non-positive
and non-integer values are rejected at both CLI argument parsing and programmatic
``build_config()`` validation without creating or mutating any config file.
"""

import argparse
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-openclaw/scripts/install_openclaw.py"


def load_installer():
    spec = importlib.util.spec_from_file_location("install_openclaw_concurrency_limits", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


installer = load_installer()


class OpenClawConcurrencyLimitsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="openclaw-concurrency-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config_path = self.root / "openclaw.json"
        self.backup_path = self.root / "openclaw.json.bak"

    def run_cli(self, *extra_args, include_api_key=True):
        cmd = [
            sys.executable, "-B", str(SCRIPT), "--config", str(self.config_path),
            "--skip-install-openclaw", "--skip-gateway", "--skip-preflight",
            *(["--api-key", "test-placeholder-key"] if include_api_key else []), *extra_args,
        ]
        return subprocess.run(
            cmd, env={"HOME": str(self.root), "PATH": os.defpath, "PYTHONUTF8": "1"},
            capture_output=True, check=False, encoding="utf-8", timeout=30,
        )

    def parse_default_args(self, *extra_args):
        argv = [str(SCRIPT), "--config", str(self.config_path), "--api-key", "test-placeholder-key", "--skip-preflight", *extra_args]
        with patch.object(sys, "argv", argv):
            return installer.parse_args()

    def assert_cli_rejected(self, result, flag):
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(flag, result.stderr)
        self.assertIn("positive integer", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertNotIn("Config written", result.stdout)
        self.assertFalse(self.config_path.exists() or self.backup_path.exists())

    def test_default_and_custom_positive_concurrency_limits(self):
        config, _metadata = installer.build_config(self.parse_default_args())
        self.assertEqual(config["agents"]["defaults"]["maxConcurrent"], 4)
        self.assertEqual(config["agents"]["defaults"]["subagents"]["maxConcurrent"], 8)
        for max_c, sub_c in ((1, 1), (6, 16), (32, 64)):
            with self.subTest(max_concurrent=max_c, subagent_max_concurrent=sub_c):
                for path in (self.config_path, self.backup_path):
                    if path.exists():
                        path.unlink()
                result = self.run_cli("--max-concurrent", str(max_c), "--subagent-max-concurrent", str(sub_c))
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                written = json.loads(self.config_path.read_text(encoding="utf-8"))
                self.assertEqual(written["agents"]["defaults"]["maxConcurrent"], max_c)
                self.assertEqual(written["agents"]["defaults"]["subagents"]["maxConcurrent"], sub_c)

    def test_cli_rejects_non_positive_concurrency_limits_before_writing_config(self):
        for flag in ("--max-concurrent", "--subagent-max-concurrent"):
            for cli_args in ((flag, "0"), (flag, "-1"), (flag, "00"), (flag, "-0"), (f"{flag}=-42",)):
                with self.subTest(cli_args=cli_args):
                    self.assert_cli_rejected(self.run_cli(*cli_args), flag)

    def test_cli_rejects_non_integer_and_mode_flagged_invalid_concurrency_values(self):
        for flag in ("--max-concurrent", "--subagent-max-concurrent"):
            for raw in ("abc", "1.5", "", "True"):
                with self.subTest(flag=flag, raw=raw):
                    self.assert_cli_rejected(self.run_cli(flag, raw), flag)
        for mode_flag in ("--precheck-only", "--dry-run"):
            for flag, bad_value in (("--max-concurrent", "0"), ("--subagent-max-concurrent", "-2")):
                with self.subTest(mode=mode_flag, flag=flag, value=bad_value):
                    result = self.run_cli(mode_flag, flag, bad_value, include_api_key=(mode_flag != "--precheck-only"))
                    self.assert_cli_rejected(result, flag)
                    self.assertNotIn("would write OpenClaw config", result.stdout)

    def test_build_config_and_helpers_validate_positive_concurrency_limits(self):
        self.assertEqual((installer.parse_positive_int("1"), installer.parse_positive_int(" 12 "), installer.parse_positive_int("+3")), (1, 12, 3))
        self.assertEqual(installer.validate_positive_int(1, "--max-concurrent"), 1)
        for bad in (0, -5, "0", "-1", "2.5", "nan", False, True, 1.5, None):
            with self.subTest(parse_bad=bad), self.assertRaises(argparse.ArgumentTypeError):
                installer.parse_positive_int(bad)
        for attr, flag in (("max_concurrent", "--max-concurrent"), ("subagent_max_concurrent", "--subagent-max-concurrent")):
            for bad_value in (0, -1, -100, False, True, None, 1.5, "0", "4"):
                with self.subTest(attr=attr, value=bad_value):
                    args = self.parse_default_args()
                    setattr(args, attr, bad_value)
                    with self.assertRaisesRegex(SystemExit, f"{flag}.*positive integer"):
                        installer.build_config(args)


if __name__ == "__main__":
    unittest.main()
