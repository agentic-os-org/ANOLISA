#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""A non-UTF-8 stdout and a mistyped provider API must not slip through.

`PYTHONIOENCODING=ascii` (or `LC_ALL=C` without `PYTHONUTF8` on older hosts)
made `apply_config()` raise `UnicodeEncodeError` while printing the non-ASCII
config path -- after the merged config had already been written. Separately,
an empty or control-character `--provider-api` was written to the config and
silently disabled the model pre-flight check.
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
SKIP_FLAGS = ["--skip-install-openclaw", "--skip-gateway", "--skip-preflight"]


class NonUtf8StdoutTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.home = self.root / "配置 家"
        self.home.mkdir()
        self.config = self.home / "openclaw 配置.json"

    def _install(self, codec: str, *extra: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [
                sys.executable, "-B", str(SCRIPT),
                "--config", str(self.config),
                "--api-key", "non-utf8-output-placeholder",
                *SKIP_FLAGS, *extra,
            ],
            env={
                "HOME": str(self.home),
                "PATH": os.defpath,
                "PYTHONUTF8": "0",
                "PYTHONCOERCECLOCALE": "0",
                "PYTHONIOENCODING": f"{codec}:strict",
            },
            capture_output=True,
            check=False,
            encoding="utf-8",
            timeout=30,
        )

    def test_non_utf8_stdout_does_not_abort_after_writing_the_config(self) -> None:
        for codec in ("ascii", "latin-1"):
            with self.subTest(codec=codec):
                self.config.unlink(missing_ok=True)
                result = self._install(codec)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertNotIn("Traceback", result.stderr, result.stderr)
                self.assertNotIn("UnicodeEncodeError", result.stderr, result.stderr)
                written = json.loads(self.config.read_text(encoding="utf-8"))
                self.assertIn("models", written)
                if codec == "ascii":
                    self.assertTrue(
                        "\\x" in result.stdout or "\\u" in result.stdout,
                        "the non-ASCII path should be printed with backslash escapes",
                    )

    def test_non_utf8_dry_run_does_not_abort(self) -> None:
        result = self._install("ascii", "--dry-run")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr, result.stderr)
        self.assertFalse(self.config.exists(), "a dry-run must not write the config")


class ProviderApiValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.config = self.root / "openclaw.json"
        self.env = {"HOME": str(self.root), "PATH": os.defpath, "PYTHONUTF8": "1"}

    def _install(self, provider_api: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [
                sys.executable, "-B", str(SCRIPT),
                "--config", str(self.config),
                "--api-key", "provider-api-validation-placeholder",
                "--provider-api", provider_api,
                *SKIP_FLAGS,
            ],
            env=self.env,
            capture_output=True,
            check=False,
            encoding="utf-8",
            timeout=30,
        )

    def test_empty_whitespace_and_control_values_are_rejected_before_writing(self) -> None:
        for value in ("", "   ", "ant\x01hropic"):
            with self.subTest(value=value):
                self.config.unlink(missing_ok=True)
                result = self._install(value)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("--provider-api", result.stderr)
                self.assertNotIn("Traceback", result.stderr, result.stderr)
                self.assertFalse(
                    self.config.exists(),
                    "an invalid provider API must be rejected before the config is written",
                )

    def test_internal_whitespace_is_rejected_before_writing(self) -> None:
        for value in (
            "anthropic messages",
            "openai completions",
            "anthropic\tmessages",
            "anthropic\nmessages",
            "anthropic\u00a0messages",
        ):
            with self.subTest(value=value):
                self.config.unlink(missing_ok=True)
                result = self._install(value)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("--provider-api", result.stderr)
                self.assertIn("whitespace or control characters", result.stderr)
                self.assertNotIn("Traceback", result.stderr, result.stderr)
                self.assertFalse(
                    self.config.exists(),
                    "an invalid provider API must be rejected before the config is written",
                )

    def test_internal_whitespace_leaves_existing_config_and_backup_untouched(self) -> None:
        original = '{"gateway": {"mode": "local"}}\n'
        self.config.write_text(original, encoding="utf-8")
        result = self._install("anthropic messages")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("--provider-api", result.stderr)
        self.assertEqual(self.config.read_text(encoding="utf-8"), original)
        self.assertFalse(self.config.with_name("openclaw.json.bak").exists())

    def test_unsupported_api_preflight_message_uses_the_normalized_value(self) -> None:
        """The pre-flight branch reads metadata['api'], so it must see the trimmed value."""
        result = subprocess.run(
            [
                sys.executable, "-B", str(SCRIPT),
                "--config", str(self.config),
                "--api-key", "provider-api-validation-placeholder",
                "--provider-api", "  openai-completions  ",
                "--skip-install-openclaw", "--skip-gateway",
            ],
            env=self.env,
            capture_output=True,
            check=False,
            encoding="utf-8",
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("unsupported provider api: openai-completions", result.stdout)
        self.assertNotIn("  openai-completions  ", result.stdout, result.stdout)

    def test_padded_value_is_normalized_for_config_preflight_and_summary(self) -> None:
        """A padded --provider-api must not desync the config, pre-flight and summary."""
        self.config.unlink(missing_ok=True)
        result = subprocess.run(
            [
                sys.executable, "-B", str(SCRIPT),
                "--config", str(self.config),
                "--api-key", "provider-api-validation-placeholder",
                "--provider-api", "  anthropic-messages  ",
                *SKIP_FLAGS,
            ],
            env=self.env,
            capture_output=True,
            check=False,
            encoding="utf-8",
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        written = json.loads(self.config.read_text(encoding="utf-8"))
        for provider in written["models"]["providers"].values():
            self.assertEqual(provider["api"], "anthropic-messages")
        self.assertNotIn("  anthropic-messages  ", result.stdout, result.stdout)
        self.assertIn("api: anthropic-messages", result.stdout, result.stdout)

    def test_supported_values_are_written_verbatim(self) -> None:
        for value in ("anthropic-messages", "openai-completions"):
            with self.subTest(value=value):
                self.config.unlink(missing_ok=True)
                result = self._install(value)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                written = json.loads(self.config.read_text(encoding="utf-8"))
                providers = written["models"]["providers"]
                self.assertTrue(providers, providers)
                for provider in providers.values():
                    self.assertEqual(provider["api"], value)


if __name__ == "__main__":
    unittest.main()
