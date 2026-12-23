#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""A FIFO --config path must be rejected instead of blocking the installer."""

import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai" / "install-openclaw" / "scripts" / "install_openclaw.py"
)
SKIP_FLAGS = ["--skip-install-openclaw", "--skip-gateway", "--skip-preflight"]


@unittest.skipUnless(hasattr(os, "mkfifo"), "requires POSIX FIFOs")
class OpenClawFifoConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="openclaw-fifo-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.fifo = self.root / "openclaw.json"
        os.mkfifo(self.fifo)
        self.env = {"HOME": str(self.root), "PATH": os.defpath, "PYTHONUTF8": "1"}

    def _run(self, config_path: Path) -> subprocess.CompletedProcess:
        return subprocess.run(
            [
                sys.executable,
                "-B",
                str(SCRIPT),
                "--config",
                str(config_path),
                "--api-key",
                "sk-test-placeholder",
                *SKIP_FLAGS,
            ],
            env=self.env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=5,
        )

    def test_fifo_config_is_rejected_without_blocking(self) -> None:
        result = self._run(self.fifo)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("not a regular file", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertTrue(stat.S_ISFIFO(self.fifo.stat().st_mode))
        self.assertEqual(set(self.root.iterdir()), {self.fifo})

    def test_symlink_to_fifo_config_is_rejected(self) -> None:
        link = self.root / "linked-openclaw.json"
        link.symlink_to(self.fifo)
        result = self._run(link)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("not a regular file", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertTrue(link.is_symlink())
        self.assertTrue(stat.S_ISFIFO(self.fifo.stat().st_mode))
        self.assertEqual(set(self.root.iterdir()), {self.fifo, link})

    def test_apply_config_directly_rejects_fifo(self) -> None:
        code = (
            "import importlib.util, sys\n"
            "spec = importlib.util.spec_from_file_location('installer', sys.argv[1])\n"
            "module = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(module)\n"
            "module.apply_config({'gateway': {'mode': 'local'}}, sys.argv[2])\n"
        )
        result = subprocess.run(
            [sys.executable, "-B", "-c", code, str(SCRIPT), str(self.fifo)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=5,
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("not a regular file", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertTrue(stat.S_ISFIFO(self.fifo.stat().st_mode))
        self.assertEqual(set(self.root.iterdir()), {self.fifo})


if __name__ == "__main__":
    unittest.main()
