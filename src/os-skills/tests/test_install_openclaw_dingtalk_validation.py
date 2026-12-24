#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Empty or control-character DingTalk policies must not reach the config.

`--dingtalk-dm-policy ""`, `"   "` and a value holding a control character
were written verbatim into channels.dingtalk (dmPolicy/groupPolicy/
messageType), leaving the channel unroutable while the installer reported
success.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-openclaw/scripts/install_openclaw.py"
SKIP_FLAGS = ["--skip-preflight", "--skip-gateway", "--skip-install-openclaw"]


class DingTalkPolicyValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.config = self.root / "openclaw.json"
        self.env = {"HOME": str(self.root), "PATH": os.defpath, "PYTHONUTF8": "1"}

    def _install(self, *extra: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [
                sys.executable, "-B", str(SCRIPT),
                "--config", str(self.config),
                "--api-key", "dingtalk-validation-placeholder",
                "--dingtalk-client-id", "ding-client-1",
                "--dingtalk-client-secret", "ding-secret-1",
                *SKIP_FLAGS, *extra,
            ],
            env=self.env,
            capture_output=True,
            check=False,
            encoding="utf-8",
            timeout=30,
        )

    def _channel(self) -> dict:
        return json.loads(self.config.read_text(encoding="utf-8"))["channels"]["dingtalk"]

    def test_empty_whitespace_and_control_values_are_rejected_before_writing(self) -> None:
        cases = (
            ("--dingtalk-dm-policy", "", "--dingtalk-dm-policy"),
            ("--dingtalk-group-policy", "   ", "--dingtalk-group-policy"),
            ("--dingtalk-message-type", "mark\x01down", "--dingtalk-message-type"),
        )
        for flag, value, expected_flag in cases:
            with self.subTest(flag=flag, value=value):
                self.config.unlink(missing_ok=True)
                result = self._install(flag, value)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(expected_flag, result.stderr)
                self.assertNotIn("Traceback", result.stderr, result.stderr)
                self.assertFalse(
                    self.config.exists(),
                    "an invalid DingTalk value must be rejected before the config is written",
                )

    def test_internal_whitespace_is_rejected_before_writing(self) -> None:
        cases = (
            ("--dingtalk-dm-policy", "open allowlist", "--dingtalk-dm-policy"),
            ("--dingtalk-group-policy", "open\tallowlist", "--dingtalk-group-policy"),
            ("--dingtalk-message-type", "mark down", "--dingtalk-message-type"),
            ("--dingtalk-client-id", "ding client", "--dingtalk-client-id"),
            ("--dingtalk-client-secret", "ding secret", "--dingtalk-client-secret"),
            ("--dingtalk-robot-code", "ding robot", "--dingtalk-robot-code"),
        )
        for flag, value, expected_flag in cases:
            with self.subTest(flag=flag, value=value):
                self.config.unlink(missing_ok=True)
                result = self._install(flag, value)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(expected_flag, result.stderr)
                self.assertIn("whitespace or control characters", result.stderr)
                self.assertNotIn("Traceback", result.stderr, result.stderr)
                self.assertFalse(
                    self.config.exists(),
                    "an invalid DingTalk value must be rejected before the config is written",
                )

    def test_internal_whitespace_leaves_existing_config_and_backup_untouched(self) -> None:
        original = '{"gateway": {"mode": "local"}}\n'
        self.config.write_text(original, encoding="utf-8")
        result = self._install("--dingtalk-dm-policy", "open allowlist")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("--dingtalk-dm-policy", result.stderr)
        self.assertEqual(self.config.read_text(encoding="utf-8"), original)
        self.assertFalse(self.config.with_name("openclaw.json.bak").exists())

    def test_defaults_and_plain_values_are_written(self) -> None:
        result = self._install()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        channel = self._channel()
        self.assertEqual(channel["dmPolicy"], "open")
        self.assertEqual(channel["groupPolicy"], "open")
        self.assertEqual(channel["messageType"], "markdown")

        self.config.unlink(missing_ok=True)
        padded = self._install("--dingtalk-message-type", "  markdown  ")
        self.assertEqual(padded.returncode, 0, padded.stdout + padded.stderr)
        self.assertEqual(self._channel()["messageType"], "markdown")

    def test_credentials_are_trimmed_and_blank_values_rejected(self) -> None:
        result = self._install(
            "--dingtalk-client-id", " ding-client-2 ",
            "--dingtalk-client-secret", "ding-secret-2\t",
            "--dingtalk-robot-code", "   ",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        channel = self._channel()
        self.assertEqual(channel["clientId"], "ding-client-2")
        self.assertEqual(channel["clientSecret"], "ding-secret-2")
        self.assertEqual(channel["robotCode"], "ding-client-2")
        for flag, value in (
            ("--dingtalk-client-id", "   "),
            ("--dingtalk-client-secret", "sec\x01ret"),
            ("--dingtalk-robot-code", "ro\x7fbot"),
        ):
            with self.subTest(flag=flag):
                self.config.unlink(missing_ok=True)
                result = self._install(flag, value)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(flag, result.stderr)
                self.assertFalse(self.config.exists())


if __name__ == "__main__":
    unittest.main()
