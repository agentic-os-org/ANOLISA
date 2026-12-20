# SPDX-License-Identifier: Apache-2.0
"""Regression tests for rejecting non-regular settings.json without python3.

In ``write_config()`` without python3, ``[[ -f "$settings_file" ]]`` let directories
and FIFOs reach ``mv -f``, leaking cleartext staging files into directories with exit 0.
"""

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

INSTALLER = Path(__file__).resolve().parents[1] / "ai/install-claude-code/scripts/install-claude-code.sh"
API_KEY = "test-claude-key-placeholder"
REQUIRED_POSIX_TOOLS = ("bash", "cat", "chmod", "cut", "date", "env", "grep", "mkdir", "mktemp", "mv", "rm", "sed", "sh", "which")


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "POSIX bash required")
class ClaudeCodeNonRegularSettingsWithoutPythonTests(unittest.TestCase):
    """Verify python3-less write_config() rejects non-regular settings.json safely."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="claude-nonregular-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home, self.bin, self.no_py, self.prefix = (self.root / n for n in ("home", "bin", "no-python3", "custom-prefix"))
        for directory in (self.home, self.bin, self.no_py, self.prefix / "bin"):
            directory.mkdir(parents=True)
        self.claude_dir, self.settings = self.home / ".claude", self.home / ".claude/settings.json"
        for tool in REQUIRED_POSIX_TOOLS:
            resolved = shutil.which(tool)
            if resolved:
                (self.no_py / tool).symlink_to(resolved)
        for name, body in (
            ("git", "exit 0"), ("tar", "exit 0"), ("gzip", "exit 0"), ("rpm", "exit 0"),
            ("curl", "exit 1"), ("node", "echo v22.0.0"),
            ("npm", 'case "$*" in "config get prefix") echo "$TEST_PREFIX" ;; "config set prefix "*) ;; esac'),
        ):
            self._stub(name, body)

    def _stub(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
        path.chmod(0o755)
        return path

    def _run_without_python3(self, api_key=API_KEY):
        path_value = f"{self.bin}:{self.no_py}"
        self.assertIsNone(shutil.which("python3", path=path_value), "python3 must not be reachable in isolated PATH")
        env = {"HOME": str(self.home), "PATH": path_value, "TEST_PREFIX": str(self.prefix), "CLAUDE_API_KEY": api_key, "LC_ALL": "C"}
        return subprocess.run([str(self.no_py / "bash"), str(INSTALLER), "--config", "--skip-tokenless"], env=env, text=True, capture_output=True, timeout=15)

    def _assert_rejected(self, res, expected_fragment, api_key=API_KEY):
        output = res.stdout + res.stderr
        self.assertEqual(res.returncode, 1, f"expected exit 1 on rejected settings path, got {res.returncode}: {output}")
        self.assertIn(expected_fragment, output, f"missing diagnostic {expected_fragment!r} in output: {output}")
        self.assertNotIn("Configuration written", res.stdout, f"must not falsely report success: {output}")
        self.assertNotIn("Done! Run", res.stdout, f"must not print Done! banner when CONFIG_WRITE_FAILED=true: {output}")
        self.assertNotIn(api_key, output, "CLAUDE_API_KEY placeholder must never be echoed into stdout/stderr")
        self.assertEqual([p.name for p in self.claude_dir.iterdir()], ["settings.json"], "must not leave hidden staging files in ~/.claude")
        return output

    def test_directory_settings_path_fails_without_moving_secret_inside(self):
        """An existing directory at ~/.claude/settings.json must be rejected without moving any staging file inside it."""
        self.settings.mkdir(parents=True)
        sentinel = self.settings / "existing.txt"
        sentinel.write_text("keep-me\n", encoding="utf-8")
        output = self._assert_rejected(self._run_without_python3(), "not a regular file")
        self.assertIn("untouched", output)
        self.assertTrue(self.settings.is_dir(), "settings.json directory must remain a directory")
        self.assertEqual([p.name for p in self.settings.iterdir()], ["existing.txt"], "cleartext staging file must not be moved inside settings.json directory")
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep-me\n")

    def test_symlink_to_directory_settings_path_fails_without_leaking_secret(self):
        """A symlink targeting a directory must not receive a staged cleartext secret file through mv -f."""
        external_dir = self.root / "external-settings-dir"
        external_dir.mkdir()
        (external_dir / "marker.txt").write_text("safe\n", encoding="utf-8")
        self.claude_dir.mkdir(parents=True)
        self.settings.symlink_to(external_dir)
        self._assert_rejected(self._run_without_python3(), "not a regular file")
        self.assertTrue(self.settings.is_symlink() and self.settings.resolve() == external_dir.resolve())
        self.assertEqual([p.name for p in external_dir.iterdir()], ["marker.txt"], "staged secret file must not be moved into symlinked directory")

    def test_fifo_and_symlink_to_fifo_settings_path_fail_without_blocking(self):
        """Direct FIFOs and symlinks to FIFOs must fail immediately without blocking or replacing the entry."""
        external_fifo = self.root / "external.fifo"
        os.mkfifo(external_fifo)
        for label, use_symlink in (("direct-fifo", False), ("symlink-to-fifo", True)):
            with self.subTest(case=label):
                if self.claude_dir.exists():
                    shutil.rmtree(self.claude_dir)
                self.claude_dir.mkdir(parents=True)
                self.settings.symlink_to(external_fifo) if use_symlink else os.mkfifo(self.settings)
                self._assert_rejected(self._run_without_python3(), "not a regular file")
                self.assertTrue(stat.S_ISFIFO(os.stat(self.settings).st_mode), f"{label}: FIFO must remain intact")
                self.assertEqual(self.settings.is_symlink(), use_symlink)

    def test_valid_symlink_to_regular_file_remains_untouched_without_python3(self):
        """A valid symlink to an existing regular JSON file must still report python3-missing and leave target bytes untouched."""
        dotfiles = self.root / "dotfiles"
        dotfiles.mkdir()
        real_settings = dotfiles / "settings.json"
        original = '{"theme": "dark"}\n'
        real_settings.write_text(original, encoding="utf-8")
        self.claude_dir.mkdir(parents=True)
        self.settings.symlink_to(real_settings)
        self._assert_rejected(self._run_without_python3(), "python3 not found")
        self.assertTrue(self.settings.is_symlink() and self.settings.resolve() == real_settings.resolve())
        self.assertEqual(real_settings.read_text(encoding="utf-8"), original)

    def test_absent_path_and_dangling_symlink_write_0600_json_without_python3(self):
        """Absent settings.json and dangling symlinks remain eligible for private 0600 atomic replacement without python3."""
        outside_target = self.root / "outside-target.json"
        for label, create_dangling in (("absent", False), ("dangling-symlink", True)):
            with self.subTest(case=label):
                if self.claude_dir.exists():
                    shutil.rmtree(self.claude_dir)
                if create_dangling:
                    self.claude_dir.mkdir(parents=True)
                    self.settings.symlink_to(outside_target)
                res = self._run_without_python3()
                output = res.stdout + res.stderr
                self.assertEqual(res.returncode, 0, f"{label}: expected fresh write success without python3: {output}")
                self.assertFalse(outside_target.exists(), "dangling symlink replacement must never materialize its external target")
                self.assertFalse(self.settings.is_symlink())
                self.assertTrue(self.settings.is_file())
                self.assertEqual(stat.S_IMODE(os.stat(self.settings).st_mode), 0o600, "fresh settings.json must keep 0600 private permissions")
                self.assertEqual(json.loads(self.settings.read_text(encoding="utf-8"))["env"]["ANTHROPIC_AUTH_TOKEN"], API_KEY)
                self.assertEqual([p.name for p in self.claude_dir.iterdir()], ["settings.json"])

    def test_pre_mv_guard_blocks_directory_created_during_staging_without_leak(self):
        """If settings.json becomes a directory after the initial guard, the pre-mv check aborts and unlinks the staging file."""
        real_mktemp = str(self.no_py / "mktemp")
        self._stub("mktemp", 'mkdir -p "$HOME/.claude/settings.json"\n' f'exec "{real_mktemp}" "$@"')
        self._assert_rejected(self._run_without_python3(), "Failed to update")
        self.assertTrue(self.settings.is_dir(), "concurrently created directory must remain untouched")
        self.assertEqual(list(self.settings.iterdir()), [], "pre-mv guard must prevent moving the staged secret file into the directory")


if __name__ == "__main__":
    unittest.main()
