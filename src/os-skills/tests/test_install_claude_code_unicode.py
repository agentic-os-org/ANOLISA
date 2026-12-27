# SPDX-License-Identifier: Apache-2.0
"""Regression tests for Unicode surrogate rejection in Claude settings."""

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

INSTALLER = (
    Path(__file__).resolve().parents[1]
    / "ai" / "install-claude-code" / "scripts" / "install-claude-code.sh"
)
API_KEY = "dummy-api-key-fixture"


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "bash required")
class ClaudeCodeSettingsUnicodeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="claude-unicode-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.prefix = self.root / "prefix"
        (self.prefix / "bin").mkdir(parents=True)
        self.settings = self.home / ".claude" / "settings.json"
        for name, body in (
            ("rpm", "exit 0"),
            ("dpkg-query", "echo 'ok installed'"),
            ("apt-get", "exit 1"),
            ("curl", "exit 1"),
            ("node", "echo v22.0.0"),
            ("npm", 'case "$*" in "config get prefix") echo "$TEST_PREFIX";; esac'),
        ):
            stub = self.bin / name
            stub.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
            stub.chmod(0o755)

    def _run(self, api_key=API_KEY):
        env = dict(
            os.environ, HOME=str(self.home), PATH=f"{self.bin}:/usr/bin:/bin",
            TEST_PREFIX=str(self.prefix), CLAUDE_API_KEY=api_key, LC_ALL="C",
        )
        env.pop("CLAUDE_CONFIG_DIR", None)
        return subprocess.run(
            ["bash", str(INSTALLER), "--config", "--skip-tokenless"],
            env=env, text=True, capture_output=True, timeout=15,
        )

    def _snapshot(self):
        return {p.name: p.read_bytes() for p in self.settings.parent.iterdir()}

    def test_lone_surrogates_in_existing_settings_fail_without_backup(self):
        self.settings.parent.mkdir(parents=True)
        old_backup = self.settings.with_name("settings.json.bak.1")
        cases = (
            ("high-value", '{"note":"\\ud800","secret":"private-token-val"}'),
            ("low-value", '{"nested":[{"item":"\\udfff"}],"secret":"private-token-val"}'),
            ("key-surrogate", '{"bad\\ud800key":"private-token-val"}'),
            ("bom-surrogate", '\ufeff{"env":{"KEEP":"private-token-val"},"x":"\\udc00"}'),
        )
        for label, payload in cases:
            with self.subTest(case=label):
                self.settings.write_text(payload, encoding="utf-8")
                old_backup.write_bytes(b"older backup")
                before = self._snapshot()
                res = self._run()
                output = res.stdout + res.stderr
                self.assertEqual(res.returncode, 1, output)
                self.assertEqual(self._snapshot(), before)
                self.assertIn("unpaired Unicode surrogate", res.stderr)
                self.assertIn("untouched", output)
                self.assertNotIn("Existing settings backed up", output)
                self.assertNotIn("Traceback", res.stderr)
                self.assertNotIn("private-token-val", output)
                self.assertNotIn(API_KEY, output)
                self.assertNotIn("Done! Run", res.stdout)

    def test_valid_unicode_and_literal_escapes_merge_with_backup(self):
        self.settings.parent.mkdir(parents=True)
        original = (
            '{"label":"中文","emoji":"\\ud83d\\ude80",'
            '"literal":"\\\\ud800","env":{"KEEP":"ok"}}\n'
        )
        self.settings.write_text(original, encoding="utf-8")
        res = self._run()
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        merged = json.loads(self.settings.read_text(encoding="utf-8"))
        self.assertEqual(merged["label"], "中文")
        self.assertEqual(merged["emoji"], "\U0001f680")
        self.assertEqual(merged["literal"], "\\ud800")
        self.assertEqual(merged["env"]["KEEP"], "ok")
        self.assertEqual(merged["env"]["ANTHROPIC_AUTH_TOKEN"], API_KEY)
        backups = list(self.settings.parent.glob("settings.json.bak.*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(encoding="utf-8"), original)
        self.assertEqual(stat.S_IMODE(os.stat(backups[0]).st_mode), 0o600)

    def test_deeply_nested_valid_settings_do_not_hit_recursion_limit(self):
        self.settings.parent.mkdir(parents=True)
        depth = 400
        self.settings.write_text(
            '{"nest":' + ("[" * depth) + '"ok"' + ("]" * depth) + "}\n",
            encoding="utf-8",
        )
        res = self._run()
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        merged = json.loads(self.settings.read_text(encoding="utf-8"))
        self.assertEqual(merged["env"]["ANTHROPIC_AUTH_TOKEN"], API_KEY)

    def test_nonregular_unicode_directory_target_untouched_without_python3(self):
        """Ensure a symlink to a Unicode directory target is rejected without python3 and leaks no staging file."""
        no_py = self.root / "no-python3"
        no_py.mkdir()
        for tool in ("bash", "cat", "chmod", "cut", "date", "env", "grep", "mkdir", "mktemp", "mv", "rm", "sed", "sh", "which"):
            resolved = shutil.which(tool)
            if resolved:
                (no_py / tool).symlink_to(resolved)
        for dep in ("git", "tar", "gzip"):
            stub = self.bin / dep
            stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            stub.chmod(0o755)

        target_dir = self.root / "配置目录"
        target_dir.mkdir()
        (target_dir / "保留.txt").write_text("unchanged\n", encoding="utf-8")
        self.settings.parent.mkdir(parents=True, exist_ok=True)
        self.settings.symlink_to(target_dir)

        env = dict(os.environ, HOME=str(self.home), PATH=f"{self.bin}:{no_py}", TEST_PREFIX=str(self.prefix), CLAUDE_API_KEY=API_KEY, LC_ALL="C.UTF-8")
        env.pop("CLAUDE_CONFIG_DIR", None)
        res = subprocess.run([str(no_py / "bash"), str(INSTALLER), "--config", "--skip-tokenless"], env=env, text=True, capture_output=True, timeout=15)
        output = res.stdout + res.stderr
        self.assertEqual(res.returncode, 1, f"expected non-regular Unicode symlink directory rejection: {output}")
        self.assertTrue(self.settings.is_symlink() and self.settings.resolve() == target_dir.resolve())
        self.assertEqual([p.name for p in target_dir.iterdir()], ["保留.txt"], "secret staging file moved into Unicode directory target")
        self.assertEqual([p.name for p in self.settings.parent.iterdir()], ["settings.json"], "unexpected staging artifact left in ~/.claude")
        self.assertIn("not a regular file", output)
        self.assertNotIn("Configuration written", res.stdout)
        self.assertNotIn("Done! Run", res.stdout)
        self.assertNotIn(API_KEY, output)


if __name__ == "__main__":
    unittest.main()
