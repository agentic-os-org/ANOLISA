# SPDX-License-Identifier: Apache-2.0
"""Regression tests for text-stream stdin handling in ecs_backup_id.py."""

from __future__ import annotations

import importlib.util
import io
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

SCRIPTS_DIR = (
    Path(__file__).resolve().parents[1]
    / "system-admin"
    / "backup-restore"
    / "scripts"
)


class TestEcsBackupIdStdin(unittest.TestCase):
    def test_accepts_text_stdin_without_buffer(self) -> None:
        if str(SCRIPTS_DIR) not in sys.path:
            sys.path.insert(0, str(SCRIPTS_DIR))
        spec = importlib.util.spec_from_file_location(
            "ecs_backup_id_text_stdin", SCRIPTS_DIR / "ecs_backup_id.py"
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        stdout = io.StringIO()
        with (
            mock.patch.object(sys, "argv", ["ecs_backup_id.py", "CreateImage"]),
            mock.patch.object(sys, "stdin", io.StringIO('{"ImageId": "m-valid123"}')),
            mock.patch.object(sys, "stdout", stdout),
        ):
            mod.main()

        self.assertEqual(stdout.getvalue().strip(), "m-valid123")


if __name__ == "__main__":
    unittest.main()
