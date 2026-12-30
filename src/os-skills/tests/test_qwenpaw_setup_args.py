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

    def test_help_flags_exit_zero_without_installing(self):
        for flag in ("-h", "--help"):
            with self.subTest(flag=flag):
                result, called = self._setup(flag)
                self.assertFalse(called)
                self.assertEqual((result.returncode, result.stderr), (0, ""))
                self.assertIn("用法:", result.stdout)
                self.assertIn("--help", result.stdout)

    def test_surrounding_ascii_whitespace_is_trimmed_before_install(self):
        result, called = self._setup("  sk-fixture\r\n", "\texample-id ", " example-value\t", "  model-a \r")
        self.assertTrue(called)
        self.assertIn("模型: model-a", result.stdout)

    def test_blank_bare_prefix_and_control_char_args_stop_before_install(self):
        for label, args in (
            ("bare-prefix", ("sk-", "example-id", "example-value")),
            ("padded-bare-prefix", ("  sk-  ", "example-id", "example-value")),
            ("blank-client-id", ("sk-fixture", "   \t", "example-value")),
            ("blank-client-secret", ("sk-fixture", "example-id", "\r\n  ")),
            ("blank-explicit-model", (*REQUIRED, "   \t")),
            ("space-in-key", ("sk-bad key", "example-id", "example-value")),
            ("newline-in-id", ("sk-fixture", "bad\nid", "example-value")),
            ("ctrl-in-secret", ("sk-fixture", "example-id", "bad\x07secret")),
            ("space-in-model", (*REQUIRED, "model name")),
        ):
            with self.subTest(case=label):
                result, called = self._setup(*args)
                self.assertFalse(called)
                self.assertNotEqual(result.returncode, 0)
                self.assertTrue(result.stderr.strip(), "expected diagnostic on stderr")


    def _setup_with_env(self, env_overrides, *args):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, command in {
                "dirname": "echo .",
                "pip": "echo pip >> calls; exit 1",
                "uv": "echo uv >> calls; exit 1",
                "curl": "exit 1",
                "sh": "exit 1",
            }.items():
                tool = root / name
                tool.write_text("#!/bin/sh\n" + command + "\n", encoding="utf-8")
                tool.chmod(0o755)
            env = {"PATH": directory}
            if env_overrides is not None:
                env.update(env_overrides)
            result = subprocess.run(
                [shutil.which("bash"), str(SCRIPT), *args],
                cwd=root,
                env=env,
                capture_output=True,
                encoding="utf-8",
                timeout=10,
            )
            return result, (root / "calls").exists(), (root / ".qwenpaw").exists()

    def test_unset_home_exits_with_clear_error_before_install(self):
        result, called, created = self._setup_with_env(None, *REQUIRED)
        self.assertEqual(result.returncode, 1)
        self.assertFalse(called)
        self.assertFalse(created)
        self.assertIn("Error: HOME must be set and non-empty.", result.stderr)
        self.assertNotIn("unbound variable", result.stderr)

    def test_invalid_home_values_exit_with_clear_error_before_install(self):
        with tempfile.TemporaryDirectory() as tmp:
            file_home = Path(tmp) / "not-a-dir"
            file_home.write_text("x", encoding="utf-8")
            for label, home_val, expected in (
                ("empty", "", "Error: HOME must be set and non-empty."),
                ("relative", "relative/home", "Error: HOME must be an absolute path:"),
                ("file", str(file_home), "Error: HOME is not a directory:"),
                ("control-char", "/tmp/bad\x07home", "Error: HOME must not contain control characters."),
            ):
                with self.subTest(case=label):
                    result, called, created = self._setup_with_env({"HOME": home_val}, *REQUIRED)
                    self.assertEqual(result.returncode, 1)
                    self.assertFalse(called)
                    self.assertFalse(created)
                    self.assertIn(expected, result.stderr)
                    self.assertNotIn("unbound variable", result.stderr)

    def test_help_flags_work_when_home_is_unset(self):
        for flag in ("-h", "--help"):
            with self.subTest(flag=flag):
                result, called, created = self._setup_with_env(None, flag)
                self.assertEqual((result.returncode, result.stderr), (0, ""))
                self.assertFalse(called)
                self.assertFalse(created)
                self.assertIn("用法:", result.stdout)


if __name__ == "__main__":
    unittest.main()
