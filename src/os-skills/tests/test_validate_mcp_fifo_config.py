#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""A FIFO config path must be rejected instead of blocking --check/--merge."""

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai" / "setup-mcp" / "scripts" / "validate_mcp.py"
)
PAYLOAD = json.dumps({"mcpServers": {"added": {"command": "node"}}})


@unittest.skipUnless(hasattr(os, "mkfifo"), "requires POSIX FIFOs")
class FifoConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="mcp-fifo-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.fifo = self.root / "settings.json"
        os.mkfifo(self.fifo)

    def _run(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=5,
        )

    def test_check_rejects_fifo_without_blocking(self) -> None:
        result = self._run("--check", str(self.fifo))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("not a regular file", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertTrue(stat.S_ISFIFO(self.fifo.stat().st_mode))

    def test_merge_rejects_fifo_without_blocking_or_writing(self) -> None:
        result = self._run(PAYLOAD, "--merge", str(self.fifo))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("not a regular file", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertTrue(stat.S_ISFIFO(self.fifo.stat().st_mode))
        self.assertEqual(set(self.root.iterdir()), {self.fifo})

    def test_symlink_to_fifo_is_rejected(self) -> None:
        link = self.root / "linked-settings.json"
        link.symlink_to(self.fifo)
        for args in (("--check", str(link)), (PAYLOAD, "--merge", str(link))):
            with self.subTest(args=args[0]):
                result = self._run(*args)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("not a regular file", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertTrue(link.is_symlink())
                self.assertTrue(stat.S_ISFIFO(self.fifo.stat().st_mode))
                self.assertEqual(set(self.root.iterdir()), {self.fifo, link})


if __name__ == "__main__":
    unittest.main()
