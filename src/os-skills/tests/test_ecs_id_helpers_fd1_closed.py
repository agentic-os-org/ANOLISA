#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""ECS ID helpers must exit 1, not 120, when fd 1 is closed after startup."""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "system-admin" / "backup-restore" / "scripts"

DRIVER = (
    "import os, runpy, sys\n"
    "sys.path.insert(0, os.path.dirname(sys.argv[1]))\n"
    "sys.argv = sys.argv[1:]\n"
    "os.close(1)\n"
    "runpy.run_path(sys.argv[0], run_name='__main__')\n"
)

CASES = (
    ("ecs_backup_id.py", ("CreateImage",), b'{"ImageId": "m-abc123"}'),
    ("ecs_snapshot_id.py", (), b'{"SnapshotId": "s-abc123"}'),
)


@unittest.skipIf(os.name == "nt", "fd semantics differ on Windows")
class EcsIdHelpersFd1ClosedTests(unittest.TestCase):
    def test_fd1_closed_after_startup_exits_one(self):
        for name, args, payload in CASES:
            with self.subTest(script=name):
                result = subprocess.run(
                    [sys.executable, "-B", "-c", DRIVER, str(SCRIPTS / name), *args],
                    input=payload,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=30,
                )
                stderr = result.stderr.decode("utf-8", "replace")
                self.assertEqual(result.returncode, 1, stderr)
                self.assertIn("Cannot write the ID to stdout", stderr)
                self.assertNotIn("Exception ignored", stderr)


if __name__ == "__main__":
    unittest.main()
