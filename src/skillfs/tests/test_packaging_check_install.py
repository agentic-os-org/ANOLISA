#!/usr/bin/env python3
"""Regression tests for skillfs/packaging/check-install.py."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "packaging" / "check-install.py"


class TestCheckInstall(unittest.TestCase):
    def _run(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT), *args],
            capture_output=True,
            text=True,
        )

    def test_missing_destdir_arg_exits_cleanly_without_traceback(self) -> None:
        proc = self._run()
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertIn("ERROR:", proc.stderr)

    def test_target_without_colon_reports_invalid_target_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dest = str(Path(tmp).resolve())
            proc = self._run(dest, "/usr/bin/skillfs")
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("invalid installation target", proc.stderr)

    def test_valid_file_and_tree_targets_succeed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            bin_dir = root / "usr" / "bin"
            bin_dir.mkdir(parents=True)
            (bin_dir / "skillfs").write_text("bin\n", encoding="utf-8")
            share = root / "usr" / "share" / "skillfs"
            share.mkdir(parents=True)
            (share / "README.md").write_text("doc\n", encoding="utf-8")

            proc = self._run(str(root), "file:/usr/bin/skillfs", "tree:/usr/share/skillfs")
            self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
