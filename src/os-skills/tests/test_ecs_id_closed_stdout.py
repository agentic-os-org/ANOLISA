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


def run_with_broken_stdout(args, data, encoding):
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    try:
        proc = subprocess.Popen(
            [sys.executable, "-B", *args],
            stdin=subprocess.PIPE,
            stdout=write_fd,
            stderr=subprocess.PIPE,
            env={**os.environ, "PYTHONIOENCODING": encoding},
        )
    finally:
        os.close(write_fd)
    _, stderr = proc.communicate(input=data, timeout=10)
    return proc.returncode, stderr


class EcsIdClosedStdoutTests(unittest.TestCase):
    def check_broken_pipe(self, args, data) -> None:
        for encoding in ("utf-8", "utf-8-sig", "utf-16"):
            with self.subTest(encoding=encoding):
                code, stderr = run_with_broken_stdout(args, data, encoding)
                self.assertEqual(code, 1, stderr)
                self.assertEqual(
                    stderr.decode(encoding), "Cannot write the ID to stdout\n"
                )

    def test_snapshot_id_broken_pipe_exits_1(self) -> None:
        self.check_broken_pipe(
            [str(SCRIPTS / "ecs_snapshot_id.py")],
            b'{"SnapshotId":"s-abc123"}',
        )

    def test_backup_id_broken_pipe_exits_1(self) -> None:
        self.check_broken_pipe(
            [str(SCRIPTS / "ecs_backup_id.py"), "CreateImage"],
            b'{"ImageId":"m-abc123"}',
        )


if __name__ == "__main__":
    unittest.main()
