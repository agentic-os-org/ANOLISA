#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""~/.claude that is not a directory must fail the config step, not the install.

`mkdir -p "$HOME/.claude"` ran under `set -e`, so a regular file at that path
(or an unwritable HOME) killed the installer before the tokenless step and the
closing banner, with no diagnostic of its own. A pathologically nested but
valid settings.json fell through to "python3 exited 1" instead of the shared
"cannot read" report.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

INSTALLER = Path(__file__).resolve().parents[1] / "ai/install-claude-code/scripts/install-claude-code.sh"
API_KEY = "sk" + "-config-dir-token"


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "POSIX bash required")
class ClaudeCodeConfigDirFailureTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="claude-config-dir-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.claude_path = self.home / ".claude"
        self.driver = self.root / "driver.sh"
        source = INSTALLER.read_text(encoding="utf-8")
        body = source[: source.rindex('\nmain "$@"')]
        self.driver.write_text(body + '\nwrite_config\nprintf "FLAG=%s\\n" "$CONFIG_WRITE_FAILED"\n', encoding="utf-8")

    def _run(self) -> subprocess.CompletedProcess:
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
            timeout=20,
            check=False,
        )

    def test_regular_file_at_claude_path_reports_instead_of_aborting(self) -> None:
        self.claude_path.write_text("keep-me\n", encoding="utf-8")
        result = self._run()
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        self.assertIn("could not be created", output)
        self.assertIn("FLAG=true", result.stdout)
        self.assertEqual(self.claude_path.read_text(encoding="utf-8"), "keep-me\n")


if __name__ == "__main__":
    unittest.main()
