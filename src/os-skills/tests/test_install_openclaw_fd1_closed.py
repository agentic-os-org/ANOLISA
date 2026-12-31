#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""install_openclaw must exit 1, not 120, when fd 1 is closed after startup."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "ai/install-openclaw/scripts/install_openclaw.py"

DRIVER = (
    "import os, runpy, sys\n"
    "sys.path.insert(0, os.path.dirname(sys.argv[1]))\n"
    "sys.argv = sys.argv[1:]\n"
    "os.close(1)\n"
    "runpy.run_path(sys.argv[0], run_name='__main__')\n"
)

# A failing main() that printed first: the nonzero SystemExit must keep its
# message and status 1 even though buffered stdout cannot flush.
SYSTEM_EXIT_DRIVER = (
    "import importlib.util, os, sys\n"
    "spec = importlib.util.spec_from_file_location('installer', sys.argv[1])\n"
    "module = importlib.util.module_from_spec(spec)\n"
    "spec.loader.exec_module(module)\n"
    "def failing_main():\n"
    "    print('partial installer output')\n"
    "    raise SystemExit('installer failed on purpose')\n"
    "module.main = failing_main\n"
    "os.close(1)\n"
    "raise SystemExit(module._run_cli())\n"
)


@unittest.skipIf(os.name == "nt", "fd semantics differ on Windows")
class InstallOpenclawFd1ClosedTests(unittest.TestCase):
    def run_driver(self, driver: str, *args: str) -> subprocess.CompletedProcess:
        # Isolate HOME and cwd so the run cannot touch the real user
        # environment, whatever the host has installed.
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, HOME=tmp)
            return subprocess.run(
                [sys.executable, "-B", "-c", driver, str(SCRIPT), *args],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=60,
                cwd=tmp,
                env=env,
            )

    def test_precheck_output_with_fd1_closed_exits_one(self):
        # --skip-install-openclaw with --skip-gateway short-circuits the
        # dependency precheck, so this does not depend on the host having
        # node >= 22 and npm.
        result = self.run_driver(
            DRIVER,
            "--precheck-only",
            "--skip-install-openclaw",
            "--skip-gateway",
        )
        stderr = result.stderr.decode("utf-8", "replace")
        self.assertEqual(result.returncode, 1, stderr)
        self.assertIn("cannot write installer output", stderr)
        self.assertNotIn("Exception ignored", stderr)

    def test_system_exit_with_fd1_closed_keeps_message_and_status(self):
        result = self.run_driver(SYSTEM_EXIT_DRIVER)
        stderr = result.stderr.decode("utf-8", "replace")
        self.assertEqual(result.returncode, 1, stderr)
        self.assertIn("installer failed on purpose", stderr)
        self.assertNotIn("Exception ignored", stderr)


if __name__ == "__main__":
    unittest.main()
