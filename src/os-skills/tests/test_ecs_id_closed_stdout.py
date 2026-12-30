#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""ECS ID helpers must exit 1, not 120, when stdout is a broken pipe."""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path

SCRIPTS = (
    Path(__file__).resolve().parents[1]
    / "system-admin"
    / "backup-restore"
    / "scripts"
)


def run_with_broken_stdout(args, data):
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    try:
        proc = subprocess.Popen(
            [sys.executable, "-B", *args],
            stdin=subprocess.PIPE,
            stdout=write_fd,
            stderr=subprocess.PIPE,
        )
    finally:
        os.close(write_fd)
    _, stderr = proc.communicate(input=data, timeout=10)
    return proc.returncode, stderr


class EcsIdClosedStdoutTests(unittest.TestCase):
    def test_snapshot_id_broken_pipe_exits_1(self) -> None:
        code, stderr = run_with_broken_stdout(
            [str(SCRIPTS / "ecs_snapshot_id.py")],
            b'{"SnapshotId":"s-abc123"}',
        )
        self.assertEqual(code, 1, stderr)
        self.assertIn(b"Cannot write", stderr)
        self.assertNotIn(b"Exception ignored", stderr)
        self.assertNotIn(b"Traceback", stderr)

    def test_backup_id_broken_pipe_exits_1(self) -> None:
        code, stderr = run_with_broken_stdout(
            [str(SCRIPTS / "ecs_backup_id.py"), "CreateImage"],
            b'{"ImageId":"m-abc123"}',
        )
        self.assertEqual(code, 1, stderr)
        self.assertIn(b"Cannot write", stderr)
        self.assertNotIn(b"Exception ignored", stderr)
        self.assertNotIn(b"Traceback", stderr)


if __name__ == "__main__":
    unittest.main()
