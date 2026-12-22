#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""A non-regular settings.json must be refused, not opened.

The python3 branch of write_config() opened ~/.claude/settings.json without
checking the file type first, so a FIFO (or a symlink to one) at that path
made open() block forever -- the installer hung instead of reporting the
path, while the no-python3 branch already rejects non-regular paths.
"""
from __future__ import annotations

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
API_KEY = "sk" + "-fifo-settings-token"


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "POSIX bash required")
class ClaudeCodeNonRegularSettingsWithPythonTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="claude-fifo-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.claude_dir = self.home / ".claude"
        self.settings = self.claude_dir / "settings.json"
        self.driver = self.root / "driver.sh"
        source = INSTALLER.read_text(encoding="utf-8")
        body = source[: source.rindex('\nmain "$@"')]
        self.driver.write_text(body + '\nwrite_config\n', encoding="utf-8")

    def _run(self, timeout: int = 10) -> subprocess.CompletedProcess:
        python_dir = str(Path(sys.executable).resolve().parent)
        env = {
            "HOME": str(self.home),
            "PATH": f"/usr/bin:/bin:{python_dir}",
            "CLAUDE_API_KEY": API_KEY,
            "LC_ALL": "C",
        }
        return subprocess.run(
            ["/bin/bash", str(self.driver)],
            env=env,
            text=True,
            capture_output=True,
            timeout=timeout,
            check=False,
        )

    def _assert_no_staging_left(self) -> None:
        names = sorted(p.name for p in self.claude_dir.iterdir()) if self.claude_dir.is_dir() else []
        extra = [n for n in names if n not in ("settings.json",)]
        self.assertEqual(extra, [], f"no staging file may be left behind: {extra}")

    def test_fifo_settings_path_is_rejected_without_hanging(self) -> None:
        self.claude_dir.mkdir(parents=True)
        os.mkfifo(self.settings)
        before_mode = os.stat(self.settings).st_mode
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("is not a regular file", result.stdout + result.stderr)
        self.assertNotIn("Configuration written", result.stdout)
        self.assertTrue(stat.S_ISFIFO(os.stat(self.settings).st_mode), "the FIFO must stay in place")
        self.assertEqual(os.stat(self.settings).st_mode, before_mode)
        self._assert_no_staging_left()

    def test_symlink_to_fifo_settings_path_is_rejected(self) -> None:
        self.claude_dir.mkdir(parents=True)
        target = self.root / "fifo-target"
        os.mkfifo(target)
        self.settings.symlink_to(target)
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("is not a regular file", result.stdout + result.stderr)
        self.assertTrue(os.path.islink(self.settings), "the symlink must stay in place")

    def test_regular_settings_file_is_still_merged(self) -> None:
        self.claude_dir.mkdir(parents=True)
        self.settings.write_text('{"permissions": {"allow": ["Bash"]}}\n', encoding="utf-8")
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        written = (self.settings.read_text(encoding="utf-8"))
        self.assertIn("ANTHROPIC_BASE_URL", written)
        self.assertIn("permissions", written)

    def test_dangling_symlink_is_still_replaced(self) -> None:
        self.claude_dir.mkdir(parents=True)
        missing = self.root / "missing-target.json"
        self.settings.symlink_to(missing)
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("is not a regular file", result.stdout + result.stderr)
        self.assertTrue(self.settings.exists(), "a dangling symlink should be replaced with a fresh document")
        self.assertIn("ANTHROPIC_BASE_URL", self.settings.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
