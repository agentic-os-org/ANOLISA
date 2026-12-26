# SPDX-License-Identifier: Apache-2.0
"""Regression tests for the backup-restore JSON field helper."""

import json
import subprocess
import sys
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "system-admin/backup-restore/scripts/json_get.py"


class BackupRestoreJsonGetTests(unittest.TestCase):
    """Verify dotted field lookup works without eval or code execution."""

    def _run(self, payload: str, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            input=payload,
            text=True,
            capture_output=True,
            timeout=15,
            check=False,
        )

    def test_reads_string_and_nested_fields(self) -> None:
        payload = json.dumps({"SnapshotId": "s-123", "Disks": {"Disk": [{"DiskId": "d-1"}]}})
        self.assertEqual(self._run(payload, ".SnapshotId").stdout.strip(), "s-123")
        self.assertEqual(self._run(payload, "SnapshotId").stdout.strip(), "s-123")
        self.assertEqual(self._run(payload, "Disks.Disk").stdout.strip(), '[{"DiskId": "d-1"}]')

    def test_formats_non_string_values_as_json(self) -> None:
        payload = json.dumps({"count": 3, "enabled": True, "missing": None})
        self.assertEqual(self._run(payload, "count").stdout.strip(), "3")
        self.assertEqual(self._run(payload, "enabled").stdout.strip(), "true")
        self.assertEqual(self._run(payload, "missing").stdout.strip(), "null")

    def test_missing_field_and_non_object_intermediate_fail(self) -> None:
        payload = json.dumps({"Disks": {"Disk": [{"DiskId": "d-1"}]}})
        missing = self._run(payload, "Disks.Missing")
        self.assertEqual(missing.returncode, 1)
        self.assertIn("missing field 'Missing'", missing.stderr)
        non_object = self._run(payload, "Disks.Disk.DiskId")
        self.assertEqual(non_object.returncode, 1)
        self.assertIn("non-object value", non_object.stderr)

    def test_empty_path_and_invalid_json_fail(self) -> None:
        empty = self._run("{}", "")
        self.assertEqual(empty.returncode, 1)
        self.assertIn("path must name at least one field", empty.stderr)
        invalid = self._run("{not json", "SnapshotId")
        self.assertEqual(invalid.returncode, 1)
        self.assertIn("invalid JSON", invalid.stderr)

    def test_crafted_path_is_not_evaluated(self) -> None:
        payload = json.dumps({"SnapshotId": "s-123"})
        result = self._run(payload, "__import__('os').system('echo pwned')")
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("pwned", result.stdout)
        self.assertNotIn("pwned", result.stderr)
        self.assertNotIn("eval(", SCRIPT.read_text(encoding="utf-8"))

    def test_help_and_argument_count(self) -> None:
        help_result = self._run("{}", "--help")
        self.assertEqual(help_result.returncode, 0)
        self.assertIn("Usage:", help_result.stdout)
        missing_arg = self._run("{}")
        self.assertEqual(missing_arg.returncode, 2)
        self.assertIn("Usage:", missing_arg.stderr)
        extra_arg = self._run("{}", "a", "b")
        self.assertEqual(extra_arg.returncode, 2)


if __name__ == "__main__":
    unittest.main()
