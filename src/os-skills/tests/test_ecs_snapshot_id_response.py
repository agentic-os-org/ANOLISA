#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Exercise the ECS CreateSnapshot response reader against raw stdin bytes."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "system-admin"
    / "backup-restore"
    / "scripts"
    / "ecs_snapshot_id.py"
)


class EcsSnapshotIdResponseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not SCRIPT.is_file():
            raise unittest.SkipTest(f"missing script: {SCRIPT}")

    def run_script(self, data: bytes) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            [sys.executable, str(SCRIPT)],
            input=data,
            capture_output=True,
            timeout=10,
            check=False,
        )

    def test_utf8_bom_response_is_accepted(self) -> None:
        result = self.run_script(b'\xef\xbb\xbf{"SnapshotId":"s-abc123"}')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"s-abc123\n")
        self.assertEqual(result.stderr, b"")

    def test_plain_response_is_accepted(self) -> None:
        result = self.run_script(b'{"SnapshotId":"s-abc123"}')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"s-abc123\n")
        self.assertEqual(result.stderr, b"")

    @unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "requires Bash")
    def test_closed_stdin_exits_with_diagnostic(self) -> None:
        result = subprocess.run(
            ["bash", "-c", 'exec "$@" 0<&-', "bash", sys.executable, str(SCRIPT)],
            input=b'{"SnapshotId":"s-abc123"}',
            capture_output=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stdout, b"")
        self.assertEqual(
            result.stderr, b"Cannot read an unambiguous CreateSnapshot response\n"
        )

    @unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "requires Bash")
    def test_closed_stdout_exits_with_diagnostic(self) -> None:
        result = subprocess.run(
            ["bash", "-c", 'exec "$@" 1>&-', "bash", sys.executable, str(SCRIPT)],
            input=b'{"SnapshotId":"s-abc123"}',
            capture_output=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, b"")
        self.assertEqual(result.stderr, b"Cannot write the ID to stdout\n")

    @unittest.skipUnless(os.name == "posix", "requires POSIX pipes")
    def test_broken_stdout_pipe_exits_with_diagnostic(self) -> None:
        read_fd, write_fd = os.pipe()
        os.close(read_fd)
        try:
            result = subprocess.run(
                [sys.executable, str(SCRIPT)],
                input=b'{"SnapshotId":"s-abc123"}',
                stdout=write_fd,
                stderr=subprocess.PIPE,
                timeout=10,
                check=False,
            )
        finally:
            os.close(write_fd)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stderr, b"Cannot write the ID to stdout\n")

    @unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "requires Bash")
    def test_backup_id_closed_stdout_exits_with_diagnostic(self) -> None:
        backup_script = SCRIPT.with_name("ecs_backup_id.py")
        for action, payload in (
            ("CreateImage", b'{"ImageId":"m-abc123"}'),
            ("CopySnapshot", b'{"SnapshotId":"s-abc123"}'),
        ):
            with self.subTest(action=action):
                result = subprocess.run(
                    [
                        "bash", "-c", 'exec "$@" 1>&-', "bash",
                        sys.executable, str(backup_script), action,
                    ],
                    input=payload,
                    capture_output=True,
                    timeout=10,
                    check=False,
                )
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(result.stdout, b"")
                self.assertEqual(result.stderr, b"Cannot write the ID to stdout\n")

    def test_backup_id_emits_id_when_stdout_is_available(self) -> None:
        backup_script = SCRIPT.with_name("ecs_backup_id.py")
        result = subprocess.run(
            [sys.executable, str(backup_script), "CreateImage"],
            input=b'{"ImageId":"m-abc123"}',
            capture_output=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"m-abc123\n")
        self.assertEqual(result.stderr, b"")

    def test_invalid_utf8_is_rejected(self) -> None:
        result = self.run_script(b'\xff{"SnapshotId":"s-abc123"}')
        self.assertEqual(result.returncode, 1)
        self.assertIn(b"Cannot read an unambiguous", result.stderr)

    def test_duplicate_serialized_key_is_rejected(self) -> None:
        result = self.run_script(
            b'{"SnapshotId":"s-one","\\u0053napshotId":"s-two"}'
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn(b"Cannot read an unambiguous", result.stderr)

    def test_non_standard_number_is_rejected(self) -> None:
        result = self.run_script(b'{"SnapshotId":"s-one","other":NaN}')
        self.assertEqual(result.returncode, 1)
        self.assertIn(b"Cannot read an unambiguous", result.stderr)

    def test_missing_or_invalid_snapshot_id_is_reported(self) -> None:
        for payload in (
            b'{"SnapshotId":null}',
            b'{"SnapshotId":"s-"}',
            b'{"SnapshotId":"d-wrong"}',
            b'{"SnapshotId":"s-abc "}',
            b"[]",
        ):
            with self.subTest(payload=payload):
                result = self.run_script(payload)
                self.assertEqual(result.returncode, 1)
                self.assertIn(b"Missing or invalid SnapshotId", result.stderr)


    def test_unknown_arguments_are_rejected_before_reading_stdin(self) -> None:
        for args in (("--bogus",), ("--bogus", "x"), ("extra",), ("snapshot",)):
            with self.subTest(args=args):
                result = subprocess.run(
                    [sys.executable, str(SCRIPT), *args],
                    input=b'{"SnapshotId":"s-abc123"}',
                    capture_output=True,
                    timeout=10,
                    check=False,
                )
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(result.stdout, b"")
                self.assertIn(b"usage:", result.stderr)
                self.assertNotIn(b"s-abc123", result.stdout)

    def test_help_prints_usage_without_reading_stdin(self) -> None:
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--help"],
            input=b'{"SnapshotId":"s-abc123"}',
            capture_output=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b"usage:", result.stdout)
        self.assertNotIn(b"s-abc123", result.stdout)

    @unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "requires Bash")
    def test_help_with_closed_stdout_exits_with_diagnostic(self) -> None:
        result = subprocess.run(
            ["bash", "-c", 'exec "$@" 1>&-', "bash", sys.executable, str(SCRIPT), "--help"],
            input=b"",
            capture_output=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stderr, b"Cannot write the ID to stdout\n")


if __name__ == "__main__":
    unittest.main()
