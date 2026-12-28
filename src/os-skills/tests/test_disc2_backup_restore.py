# SPDX-License-Identifier: Apache-2.0
"""Check the encoding of the full JSON response before field lookup."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "system-admin/backup-restore/scripts/json_get.py"
)


class BackupRestoreJsonEncodingTests(unittest.TestCase):
    def _snapshot_id(self, description: str) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as tmp:
            producer = Path(tmp) / "snapshot-info"
            producer.write_text(
                r"""#!/bin/sh
printf '{"SnapshotId":"s-test","Description":"%b"}\n' "$1"
""",
                encoding="utf-8",
            )
            producer.chmod(0o700)
            payload = subprocess.check_output([str(producer), description], timeout=10)

        # Pin the permissive stdin mode even on hosts with strict locale defaults.
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT), ".SnapshotId"],
            input=payload,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={"PYTHONIOENCODING": "utf-8:surrogateescape"},
            timeout=10,
        )

    def test_invalid_utf8_in_sibling_rejects_entire_response(self) -> None:
        result = self._snapshot_id(r"backup-\0377")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, b"")
        self.assertTrue(
            result.stderr.startswith(b"json_get: invalid JSON:"), result.stderr
        )
        self.assertNotIn(b"Traceback", result.stderr)

    def test_valid_utf8_in_sibling_allows_lookup(self) -> None:
        result = self._snapshot_id("backup-\U0001f4e6")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"s-test\n")
        self.assertEqual(result.stderr, b"")


if __name__ == "__main__":
    unittest.main()
