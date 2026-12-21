#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""A mode-000 directory before ".." must not let merge overwrite a config.

os.path.isdir() is stat()-based and stays True for a directory this process
cannot search, so "blocked/../settings.json" passed the dot-segment check;
open() then failed with EACCES, os.path.exists() reported False, and merge
replaced the real settings file with an empty base plus the new servers.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "ai" / "setup-mcp" / "scripts" / "validate_mcp.py"
PAYLOAD = json.dumps({"mcpServers": {"added": {"command": "uvx"}}})
EXISTING = b'{"theme": "dark", "mcpServers": {"keep": {"command": "npx"}}}\n'
NOT_A_DIRECTORY = "ERROR: Config path goes through a missing directory or a file: "


def _run(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-I", "-B", str(SCRIPT), *args],
        cwd=cwd,
        env={"PATH": os.defpath, "HOME": str(cwd), "XDG_CACHE_HOME": str(cwd / "cache")},
        capture_output=True,
        check=False,
        encoding="utf-8",
        timeout=10,
    )


@unittest.skipIf(
    os.name != "posix" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    "Requires non-root POSIX permissions",
)
class UnsearchableDotDotTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.config = self.root / "settings.json"
        self.config.write_bytes(EXISTING)
        (self.root / "settings.json.bak").write_bytes(b"older backup")
        self.blocked = self.root / "blocked"
        self.blocked.mkdir()
        self.addCleanup(self._restore_permissions)
        self.blocked.chmod(0o000)

    def _restore_permissions(self):
        try:
            self.blocked.chmod(0o755)
        except OSError:
            pass

    def test_merge_rejects_dotdot_through_unsearchable_directory(self):
        name = os.path.join("blocked", "..", "settings.json")
        result = _run(self.root, PAYLOAD, "--merge", name)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn(NOT_A_DIRECTORY + name, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.config.read_bytes(), EXISTING)
        self.assertEqual((self.root / "settings.json.bak").read_bytes(), b"older backup")

    def test_check_rejects_dotdot_through_unsearchable_directory(self):
        name = os.path.join("blocked", "..", "settings.json")
        result = _run(self.root, "--check", name)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(NOT_A_DIRECTORY + name, result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_unsearchable_directory_itself_is_not_written_through(self):
        name = os.path.join("blocked", "nested", "settings.json")
        result = _run(self.root, PAYLOAD, "--merge", name)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.config.read_bytes(), EXISTING)


if __name__ == "__main__":
    unittest.main()
