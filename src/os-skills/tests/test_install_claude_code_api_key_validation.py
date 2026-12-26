#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for CLAUDE_API_KEY validation in install-claude-code.sh."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

INSTALLER = Path(__file__).resolve().parents[1] / "ai/install-claude-code/scripts/install-claude-code.sh"
REQUIRED_POSIX_TOOLS = (
    "bash", "cat", "chmod", "cut", "date", "env", "grep",
    "mkdir", "mktemp", "mv", "rm", "sed", "sh", "which",
)


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "POSIX bash required")
class ClaudeCodeApiKeyValidationTests(unittest.TestCase):
    """Verify --config rejects control-character and whitespace-only keys on all paths."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="claude-apikey-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.bin = self.root / "bin"
        self.tools = self.root / "tools"
        self.python_bin = self.root / "python"
        self.prefix = self.root / "custom-prefix"
        for directory in (self.home, self.bin, self.tools, self.prefix / "bin"):
            directory.mkdir(parents=True)
        self.python_bin.mkdir()
        (self.python_bin / "python3").symlink_to(sys.executable)
        self.claude_dir = self.home / ".claude"
        self.settings = self.claude_dir / "settings.json"

        for tool in REQUIRED_POSIX_TOOLS:
            resolved = shutil.which(tool)
            if resolved:
                (self.tools / tool).symlink_to(resolved)
        for name, body in (
            ("git", "exit 0"), ("tar", "exit 0"), ("gzip", "exit 0"), ("rpm", "exit 0"),
            ("curl", "exit 1"), ("node", "echo v22.0.0"),
            ("npm", 'case "$*" in "config get prefix") echo "$TEST_PREFIX" ;; esac'),
        ):
            stub = self.bin / name
            stub.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
            stub.chmod(0o755)

    def _run(
        self,
        *,
        api_key: str | None = None,
        stdin_data: str = "",
        with_python3: bool = True,
        locale: str = "C",
    ) -> subprocess.CompletedProcess[str]:
        # An inherited PATH can select the host's apt tools before the rpm stub.
        path_value = f"{self.bin}:{self.tools}"
        if with_python3:
            path_value = f"{self.python_bin}:{path_value}"
        expected_python = str(self.python_bin / "python3") if with_python3 else None
        self.assertEqual(shutil.which("python3", path=path_value), expected_python)
        for tool in ("apt-get", "dpkg-query", "sudo"):
            self.assertIsNone(shutil.which(tool, path=path_value))
        env = {
            "HOME": str(self.home),
            "PATH": path_value,
            "TEST_PREFIX": str(self.prefix),
            "LC_ALL": locale,
            "PYTHONCOERCECLOCALE": "0",
        }
        if api_key is not None:
            env["CLAUDE_API_KEY"] = api_key
        return subprocess.run(
            [str(self.tools / "bash"), str(INSTALLER), "--config", "--skip-tokenless"],
            env=env,
            input=stdin_data,
            text=True,
            capture_output=True,
            timeout=15,
        )

    def test_control_char_and_whitespace_keys_rejected_on_both_paths(self) -> None:
        cases = (
            ("lf", "secret-lf\ninjected", "control characters", "secret-lf"),
            ("cr", "secret-cr\r", "control characters", "secret-cr"),
            ("tab", "secret-tab\tvalue", "control characters", "secret-tab"),
            ("esc", "secret-esc\x1b[31m", "control characters", "secret-esc"),
            ("del", "secret-del\x7fend", "control characters", "secret-del"),
            ("spaces", "   ", "whitespace-only", None),
        )
        for with_python3 in (True, False):
            for label, bad_key, expected, leak_probe in cases:
                with self.subTest(python3=with_python3, case=label):
                    if self.claude_dir.exists():
                        shutil.rmtree(self.claude_dir)
                    res = self._run(api_key=bad_key, with_python3=with_python3)
                    output = res.stdout + res.stderr
                    self.assertEqual(res.returncode, 1, output)
                    self.assertIn(expected, output)
                    self.assertNotIn("Install python3", output)
                    self.assertNotIn("Configuration written", res.stdout)
                    self.assertNotIn("Done! Run", res.stdout)
                    if leak_probe:
                        self.assertNotIn(leak_probe, output)
                    self.assertFalse(self.claude_dir.exists())

    def test_rejects_unicode_blank_and_c1_control_keys_under_c_locale(self) -> None:
        original = '{"env": {"KEEP": "yes"}}\n'
        cases = (
            ("unicode-spaces", "\u00a0\u3000", "whitespace-only", None),
            ("unicode-line-sep", "\u2028\u2029", "whitespace-only", None),
            (
                "unicode-other-spaces",
                " \u1680\u2000\u200a\u202f\u205f\ufeff ",
                "whitespace-only",
                None,
            ),
            ("c1-nel", "secret-c1\u0085tail", "control characters", "secret-c1"),
            ("c1-bounds", "secret-c1\u0080\u009ftail", "control characters", "secret-c1"),
            (
                "c1-after-c2-char",
                "secret-c1\u00a3\u0085tail",
                "control characters",
                "secret-c1",
            ),
        )
        for with_python3 in (True, False):
            for existing_settings in (False, True):
                for label, bad_key, expected, leak_probe in cases:
                    with self.subTest(
                        python3=with_python3,
                        existing=existing_settings,
                        case=label,
                    ):
                        if self.claude_dir.exists():
                            shutil.rmtree(self.claude_dir)
                        if existing_settings:
                            self.claude_dir.mkdir(parents=True)
                            self.settings.write_text(original, encoding="utf-8")
                        res = self._run(
                            api_key=bad_key,
                            with_python3=with_python3,
                            locale="C",
                        )
                        output = res.stdout + res.stderr
                        self.assertEqual(res.returncode, 1, output)
                        self.assertIn(expected, output)
                        self.assertNotIn("Install python3", output)
                        self.assertNotIn("python3 not found", output)
                        self.assertNotIn("Configuration written", res.stdout)
                        self.assertNotIn("Done! Run", res.stdout)
                        if leak_probe:
                            self.assertNotIn(leak_probe, output)
                        if existing_settings:
                            self.assertEqual(
                                self.settings.read_text(encoding="utf-8"),
                                original,
                            )
                            self.assertEqual(
                                list(self.claude_dir.glob("settings.json.bak*")),
                                [],
                            )
                        else:
                            self.assertFalse(self.claude_dir.exists())

    def test_interactive_crlf_key_is_rejected_without_writing_settings(self) -> None:
        res = self._run(api_key=None, stdin_data="secret-crlf-token\r\n", with_python3=True)
        output = res.stdout + res.stderr
        self.assertEqual(res.returncode, 1, output)
        self.assertIn("control characters", output)
        self.assertNotIn("secret-crlf-token", output)
        self.assertFalse(self.settings.exists())

    def test_printable_key_with_quotes_and_spaces_still_succeeds(self) -> None:
        printable_key = 'sk-valid "quoted" \\ key'
        for with_python3 in (True, False):
            with self.subTest(python3=with_python3):
                if self.claude_dir.exists():
                    shutil.rmtree(self.claude_dir)
                res = self._run(api_key=printable_key, with_python3=with_python3)
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                written = json.loads(self.settings.read_text(encoding="utf-8"))
                self.assertEqual(written["env"]["ANTHROPIC_AUTH_TOKEN"], printable_key)

    def test_printable_unicode_keys_succeed_under_c_locale(self) -> None:
        keys = (
            ("utf8-mixed", "sk-valid-\u6d4b\u8bd5-cl\u00e9-\U0001f511"),
            ("utf8-c2-and-e2", "sk-c2-\u00a3\u00a9\u00b1-dash-\u2014-euro-\u20ac"),
            ("utf8-leading-nbsp", "\u00a0sk-leading-nbsp-valid"),
        )
        for with_python3 in (True, False):
            for label, valid_key in keys:
                with self.subTest(python3=with_python3, case=label):
                    if self.claude_dir.exists():
                        shutil.rmtree(self.claude_dir)
                    res = self._run(
                        api_key=valid_key,
                        with_python3=with_python3,
                        locale="C",
                    )
                    self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                    written = json.loads(self.settings.read_text(encoding="utf-8"))
                    self.assertEqual(written["env"]["ANTHROPIC_AUTH_TOKEN"], valid_key)


if __name__ == "__main__":
    unittest.main()
