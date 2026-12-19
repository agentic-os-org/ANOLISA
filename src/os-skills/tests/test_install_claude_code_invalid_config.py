# SPDX-License-Identifier: Apache-2.0
"""Regression tests for install-claude-code.sh invalid settings.json exit status."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai/install-claude-code/scripts/install-claude-code.sh"
)


class InstallClaudeCodeInvalidConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.prefix = self.root / "custom-prefix"
        (self.prefix / "bin").mkdir(parents=True)
        self.settings = self.home / ".claude/settings.json"
        self._stub("rpm", "exit 0")
        self._stub("curl", "exit 1")
        self._stub("node", "echo v22.0.0")
        self._stub(
            "npm",
            'case "$*" in\n'
            '"config get prefix") echo "$TEST_PREFIX" ;;\n'
            '"config set prefix "*) ;;\n'
            'esac',
        )

    def _stub(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
        path.chmod(0o755)

    def _run(self, *args):
        env = dict(
            os.environ,
            HOME=str(self.home),
            PATH=f"{self.bin}:/usr/bin:/bin",
            TEST_PREFIX=str(self.prefix),
            CLAUDE_API_KEY="dummy-api-key-fixture",
        )
        return subprocess.run(
            ["bash", str(SCRIPT), *args],
            env=env,
            text=True,
            capture_output=True,
            timeout=15,
        )

    def test_invalid_existing_settings_exits_nonzero_and_leaves_file_untouched(self):
        self.settings.parent.mkdir(parents=True, exist_ok=True)
        self.settings.write_text("{broken", encoding="utf-8")
        res = self._run("--config")
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(self.settings.read_text(encoding="utf-8"), "{broken")
        self.assertNotIn("Done! Run", res.stdout)

    def test_valid_existing_settings_merges_and_exits_zero(self):
        self.settings.parent.mkdir(parents=True, exist_ok=True)
        self.settings.write_text('{"existing": true}\n', encoding="utf-8")
        res = self._run("--config")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        merged = json.loads(self.settings.read_text(encoding="utf-8"))
        self.assertTrue(merged["existing"])


if __name__ == "__main__":
    unittest.main()
