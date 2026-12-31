# SPDX-License-Identifier: Apache-2.0
"""Regression tests for closed stdout handling in backup-restore json_get.py."""

from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "system-admin"
    / "backup-restore"
    / "scripts"
    / "json_get.py"
)


class TestJsonGetClosedStdout(unittest.TestCase):
    def test_closed_fd1_at_startup_exits_1_without_traceback(self) -> None:
        proc = subprocess.run(
            ["bash", "-c", f'exec 1>&-; "{sys.executable}" "{SCRIPT}" --help'],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("error: cannot write usage text", proc.stderr)
        self.assertNotIn("AttributeError", proc.stderr)

    def test_closed_fd1_after_startup_exits_1_cleanly(self) -> None:
        code = (
            "import importlib.util, os, sys; "
            f"spec = importlib.util.spec_from_file_location('jg', {str(SCRIPT)!r}); "
            "mod = importlib.util.module_from_spec(spec); "
            "spec.loader.exec_module(mod); "
            "os.close(1); "
            "sys.exit(mod.main(['json_get.py', '--help']))"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("error: cannot write usage text", proc.stderr)
        self.assertNotIn("Exception ignored", proc.stderr)


if __name__ == "__main__":
    unittest.main()
