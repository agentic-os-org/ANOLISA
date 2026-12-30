#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Exercise the ECS CreateSnapshot response reader against raw stdin bytes."""

from __future__ import annotations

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
        self.assertEqual(result.stdout.decode().strip(), "s-abc123")

    def test_plain_response_is_accepted(self) -> None:
        result = self.run_script(b'{"SnapshotId":"s-abc123"}')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.decode().strip(), "s-abc123")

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


if __name__ == "__main__":
    unittest.main()
