#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Internal whitespace in provider API and DingTalk options must be rejected.

`--provider-api "anthropic messages"` and DingTalk policies or credentials
with an embedded space were written verbatim into openclaw.json while the
installer exited 0; a spaced provider API also skipped the model pre-flight
check because it no longer equalled `anthropic-messages`.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-openclaw/scripts/install_openclaw.py"
SKIP_FLAGS = ["--skip-preflight", "--skip-gateway", "--skip-install-openclaw"]
DINGTALK_CREDENTIALS = ("--dingtalk-client-id", "ding-client-1", "--dingtalk-client-secret", "ding-secret-1")


def _load_module():
    spec = importlib.util.spec_from_file_location("install_openclaw_internal_whitespace", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class InternalWhitespaceCliTests(unittest.TestCase):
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
                "--api-key", "internal-whitespace-placeholder",
                *SKIP_FLAGS, *extra,
            ],
            env=self.env,
            capture_output=True,
            check=False,
            encoding="utf-8",
            timeout=30,
        )

    def _assert_rejected(self, flag: str, value: str, *extra: str) -> None:
        result = self._install(*extra, flag, value)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(flag, result.stderr)
        self.assertIn("whitespace", result.stderr)
        self.assertNotIn("Traceback", result.stderr, result.stderr)
        self.assertFalse(self.config.exists(), "the config must not be written for an invalid value")

    def test_provider_api_with_internal_whitespace_is_rejected_before_writing(self) -> None:
        for value in ("anthropic messages", "openai\tcompletions", "anthropic\u00a0messages"):
            with self.subTest(value=value):
                self._assert_rejected("--provider-api", value)

    def test_dingtalk_policies_with_internal_whitespace_are_rejected_before_writing(self) -> None:
        for flag in ("--dingtalk-dm-policy", "--dingtalk-group-policy", "--dingtalk-message-type"):
            with self.subTest(flag=flag):
                self._assert_rejected(flag, "open allowlist", *DINGTALK_CREDENTIALS)

    def test_dingtalk_credentials_with_internal_whitespace_are_rejected_before_writing(self) -> None:
        for flag, value in (
            ("--dingtalk-client-id", "ding client"),
            ("--dingtalk-client-secret", "ding secret"),
            ("--dingtalk-robot-code", "ro bot"),
        ):
            with self.subTest(flag=flag):
                self._assert_rejected(flag, value, *DINGTALK_CREDENTIALS)

    def test_existing_config_and_backup_stay_untouched(self) -> None:
        original = json.dumps({"mcpServers": {"keep": {"command": "uvx"}}})
        self.config.write_text(original, encoding="utf-8")
        backup = self.root / "openclaw.json.bak"
        backup.write_text("prior-backup", encoding="utf-8")
        result = self._install("--provider-api", "anthropic messages")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.config.read_text(encoding="utf-8"), original)
        self.assertEqual(backup.read_text(encoding="utf-8"), "prior-backup")

    def test_padded_and_plain_values_are_still_accepted(self) -> None:
        result = self._install(
            "--provider-api", "  anthropic-messages  ",
            *DINGTALK_CREDENTIALS,
            "--dingtalk-dm-policy", "  open  ",
            "--dingtalk-message-type", " markdown ",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        written = json.loads(self.config.read_text(encoding="utf-8"))
        for provider in written["models"]["providers"].values():
            self.assertEqual(provider["api"], "anthropic-messages")
        channel = written["channels"]["dingtalk"]
        self.assertEqual(channel["dmPolicy"], "open")
        self.assertEqual(channel["messageType"], "markdown")
        self.assertEqual(channel["clientId"], "ding-client-1")


class InternalWhitespaceUnitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = _load_module()

    def test_validators_reject_internal_whitespace(self) -> None:
        cases = (
            (self.module.validate_provider_api, "anthropic messages", "--provider-api"),
            (self.module.validate_dingtalk_policy, "open allowlist", "--dingtalk-dm-policy"),
            (self.module.clean_dingtalk_credential, "ding secret", "--dingtalk-client-secret"),
        )
        for validator, value, flag in cases:
            with self.subTest(flag=flag):
                with self.assertRaises(SystemExit) as raised:
                    validator(value, flag)
                message = str(raised.exception.code)
                self.assertIn(flag, message)
                self.assertIn("whitespace or control characters", message)

    def test_secret_value_is_not_echoed_in_the_error(self) -> None:
        with self.assertRaises(SystemExit) as raised:
            self.module.clean_dingtalk_credential("ding secret", "--dingtalk-client-secret")
        self.assertNotIn("ding secret", str(raised.exception.code))

    def test_padded_values_are_stripped(self) -> None:
        self.assertEqual(self.module.validate_provider_api("  openai-completions  "), "openai-completions")
        self.assertEqual(self.module.validate_dingtalk_policy("  open  ", "--dingtalk-dm-policy"), "open")
        self.assertEqual(self.module.clean_dingtalk_credential("  ding-client  ", "--dingtalk-client-id"), "ding-client")

    def test_control_characters_keep_the_combined_message(self) -> None:
        cases = (
            (self.module.validate_provider_api, "ant\x01hropic", "--provider-api"),
            (self.module.validate_dingtalk_policy, "mark\x7fdown", "--dingtalk-message-type"),
            (self.module.clean_dingtalk_credential, "ding\x1fsecret", "--dingtalk-client-secret"),
        )
        for validator, value, flag in cases:
            with self.subTest(flag=flag):
                with self.assertRaises(SystemExit) as raised:
                    validator(value, flag)
                self.assertIn("whitespace or control characters", str(raised.exception.code))

    def test_blank_and_non_string_values_are_still_rejected(self) -> None:
        cases = (
            (self.module.validate_provider_api, "", "--provider-api"),
            (self.module.validate_dingtalk_policy, "   ", "--dingtalk-dm-policy"),
            (self.module.clean_dingtalk_credential, "\t", "--dingtalk-client-id"),
            (self.module.validate_provider_api, None, "--provider-api"),
        )
        for validator, value, flag in cases:
            with self.subTest(flag=flag, value=value):
                with self.assertRaises(SystemExit) as raised:
                    validator(value, flag)
                self.assertIn(flag, str(raised.exception.code))


if __name__ == "__main__":
    unittest.main()
