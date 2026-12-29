# SPDX-License-Identifier: Apache-2.0
"""Regression tests for the backup-restore JSON field helper."""

import json
import os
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

    def test_only_one_leading_dot_is_optional(self) -> None:
        payload = '{"SnapshotId":"s-123","Disk":{"Id":1}}'
        for path in ("..SnapshotId", "...Disk.Id", ".Disk..Id", "Disk.Id."):
            with self.subTest(path=path):
                result = self._run(payload, path)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, "")
                self.assertIn("json_get: empty path segment", result.stderr)

    def test_unrepresentable_input_fails_without_partial_output(self) -> None:
        # CPython 3.12 on Linux can decode 5,000 nested arrays.
        depth = 20_000
        nested = "[" * depth + "]" * depth
        for value in ("NaN", "Infinity", "-Infinity", nested):
            with self.subTest(value=value[:16]):
                result = self._run('{"field":' + value + "}", "field")
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, "")
                self.assertIn("json_get: invalid JSON:", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
        result = self._run('{"ok":1,"bad":NaN}', "ok")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")

    def test_overflow_does_not_emit_infinity_or_block_other_fields(self) -> None:
        payload = '{"overflow":[1e999],"normal":1.25,"text":"NaN"}'
        result = self._run(payload, "overflow")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertIn("json_get:", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self._run(payload, "normal").stdout, "1.25\n")
        self.assertEqual(self._run(payload, "text").stdout, "NaN\n")

    def test_surrogate_handling(self) -> None:
        for value in (r'"\ud800"', r'"\udc80"', r'["\udfff"]', r'{"\ud800":1}'):
            with self.subTest(value=value):
                result = self._run('{"field":' + value + "}", "field")
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, "")
                self.assertIn("json_get:", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
        result = self._run(r'{"field":"\ud83d\udce6"}', ".field")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "\U0001f4e6\n")

    def test_invalid_utf8_in_unselected_field_rejects_whole_document(self) -> None:
        payload = b'{"SnapshotId":"s-test","Description":"backup-\xff"}\n'
        result = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), ".SnapshotId"],
            input=payload,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=15,
            check=False,
            env={"PYTHONIOENCODING": "utf-8:surrogateescape"},
        )
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, b"")
        self.assertTrue(result.stderr.startswith(b"json_get: invalid JSON:"))
        self.assertNotIn(b"Traceback", result.stderr)

    def test_surrogate_outside_selected_field_rejects_whole_document(self) -> None:
        payload = '{"SnapshotId":"s-test","Description":"backup-\\ud800"}'
        result = self._run(payload, ".SnapshotId")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertIn("json_get: invalid JSON:", result.stderr)

    def test_valid_utf8_description_does_not_block_other_fields(self) -> None:
        payload = '{"SnapshotId":"s-test","Description":"backup-\\u4e2d"}'
        result = self._run(payload, ".SnapshotId")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "s-test\n")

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

    def _run_raw(self, payload: bytes, *args: str, env: dict[str, str]) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            input=payload,
            capture_output=True,
            timeout=15,
            check=False,
            env=env,
        )

    def test_legacy_stdio_encoding_still_reads_and_writes_utf8(self) -> None:
        env = dict(os.environ, PYTHONIOENCODING="ascii")
        payload = json.dumps({"field": "中文", "emoji": "📦"}, ensure_ascii=False)
        result = self._run_raw(payload.encode("utf-8"), "field", env=env)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))
        self.assertEqual(result.stdout.decode("utf-8").strip(), "中文")
        structured = self._run_raw(payload.encode("utf-8"), "emoji", env=env)
        self.assertEqual(structured.returncode, 0, structured.stderr.decode("utf-8", "replace"))
        self.assertEqual(structured.stdout.decode("utf-8").strip(), "📦")

    def test_duplicate_keys_reject_whole_document(self) -> None:
        cases = (
            ('{"SnapshotId":"s-real","SnapshotId":"s-shadow"}', ".SnapshotId"),
            (r'{"SnapshotId":"s-real","\u0053napshotId":"s-shadow"}', ".SnapshotId"),
            ('{"Disks":{"Disk":"d-1","Disk":"d-2"}}', "Disks.Disk"),
            ('{"SnapshotId":"s-1","Meta":{"a":1,"a":2}}', ".SnapshotId"),
            ('{"SnapshotId":"s-1","Items":[{"id":1,"id":2}]}', ".SnapshotId"),
        )
        for payload, path in cases:
            with self.subTest(payload=payload, path=path):
                result = self._run(payload, path)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, "")
                self.assertEqual(
                    result.stderr.strip(),
                    "json_get: invalid JSON: duplicate JSON key",
                )
                self.assertNotIn("Traceback", result.stderr)

    def test_duplicate_non_ascii_or_surrogate_key_fails_cleanly_under_ascii(self) -> None:
        env = dict(os.environ, PYTHONIOENCODING="ascii")
        payloads = (
            '{"键":"first","键":"second"}'.encode(),
            b'{"\\ud800":"first","\\ud800":"second"}',
        )
        for payload in payloads:
            with self.subTest(payload=payload):
                result = self._run_raw(payload, "键", env=env)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, b"")
                self.assertEqual(
                    result.stderr.strip(),
                    b"json_get: invalid JSON: duplicate JSON key",
                )
                self.assertNotIn(b"Traceback", result.stderr)

    def test_same_key_in_distinct_sibling_objects_succeeds(self) -> None:
        payload = json.dumps({"first": {"Id": "d-1"}, "second": {"Id": "d-2"}})
        result = self._run(payload, "first.Id")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "d-1\n")

    def test_invalid_utf8_stdin_reports_invalid_json_without_traceback(self) -> None:
        env = dict(os.environ, PYTHONIOENCODING="ascii")
        result = self._run_raw(b'{"field":"\xff"}', "field", env=env)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, b"")
        self.assertIn(b"json_get: invalid JSON", result.stderr)
        self.assertNotIn(b"Traceback", result.stderr)

    def test_bom_prefixed_stdin_is_accepted(self) -> None:
        env = dict(os.environ, PYTHONIOENCODING="ascii")
        payload = b"\xef\xbb\xbf" + json.dumps({"SnapshotId": "s-123"}).encode("utf-8")
        result = self._run_raw(payload, ".SnapshotId", env=env)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))
        self.assertEqual(result.stdout, b"s-123\n")


if __name__ == "__main__":
    unittest.main()
