#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Report a missing or unreadable stdin in the backup-restore JSON helper."""

from __future__ import annotations

import importlib.util
import io
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "system-admin/backup-restore/scripts/json_get.py"
)


def _load_script():
    spec = importlib.util.spec_from_file_location("json_get_tested", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Unreadable(io.StringIO):
    def read(self, *args, **kwargs):
        raise OSError("stdin is unreadable")


class InvalidUtf8(io.StringIO):
    def read(self, *args, **kwargs):
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")


class NotText(io.StringIO):
    def read(self, *args, **kwargs):
        return 42


class JsonGetStdinTests(unittest.TestCase):
    def setUp(self) -> None:
        self.module = _load_script()

    def run_main(self, argv, stdin):
        output, errors = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(self.module.sys, "stdin", stdin),
            mock.patch.object(self.module.sys, "stdout", output),
            mock.patch.object(self.module.sys, "stderr", errors),
        ):
            status = self.module.main(argv)
        return status, output.getvalue(), errors.getvalue()

    def test_text_stdin_reads_the_field(self) -> None:
        status, output, errors = self.run_main(
            ["json_get.py", ".SnapshotId"], io.StringIO('{"SnapshotId":"s-123"}')
        )
        self.assertEqual((status, output, errors), (0, "s-123\n", ""))

    def test_binary_stdin_reads_the_field(self) -> None:
        status, output, errors = self.run_main(
            ["json_get.py", "SnapshotId"], io.BytesIO(b'{"SnapshotId":"s-123"}')
        )
        self.assertEqual((status, output, errors), (0, "s-123\n", ""))

    def test_missing_stdin_reports_diagnostic(self) -> None:
        status, output, errors = self.run_main(["json_get.py", ".SnapshotId"], None)
        self.assertEqual(status, 1)
        self.assertEqual(output, "")
        self.assertEqual(errors, "json_get: stdin is unavailable\n")

    def test_unreadable_stdin_reports_diagnostic(self) -> None:
        status, output, errors = self.run_main(
            ["json_get.py", ".SnapshotId"], Unreadable()
        )
        self.assertEqual(status, 1)
        self.assertEqual(output, "")
        self.assertEqual(
            errors, "json_get: cannot read stdin: stdin is unreadable\n"
        )

    def test_closed_stdin_reports_diagnostic(self) -> None:
        stream = io.StringIO('{"SnapshotId":"s-123"}')
        stream.close()
        status, output, errors = self.run_main(["json_get.py", ".SnapshotId"], stream)
        self.assertEqual(status, 1)
        self.assertEqual(output, "")
        self.assertEqual(
            errors, "json_get: cannot read stdin: I/O operation on closed file\n"
        )

    def test_invalid_utf8_stdin_still_reports_invalid_json(self) -> None:
        status, output, errors = self.run_main(
            ["json_get.py", ".SnapshotId"], InvalidUtf8()
        )
        self.assertEqual(status, 1)
        self.assertEqual(output, "")
        self.assertTrue(errors.startswith("json_get: invalid JSON:"), errors)

    def test_non_text_read_result_reports_diagnostic(self) -> None:
        status, output, errors = self.run_main(["json_get.py", ".SnapshotId"], NotText())
        self.assertEqual(status, 1)
        self.assertEqual(output, "")
        self.assertEqual(errors, "json_get: stdin is not text or bytes\n")

    def test_closed_stdin_cli_reports_diagnostic(self) -> None:
        if os.name != "posix" or shutil.which("bash") is None:
            self.skipTest("closing file descriptor 0 needs a POSIX shell")
        result = subprocess.run(
            ["bash", "-c", '"$0" -B "$1" .SnapshotId 0<&-', sys.executable, str(SCRIPT)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "json_get: stdin is unavailable\n")


if __name__ == "__main__":
    unittest.main()
