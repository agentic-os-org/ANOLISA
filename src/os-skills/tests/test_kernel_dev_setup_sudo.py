#!/usr/bin/env python3
"""Regression tests for setup.sh privilege checks when sudo is unavailable."""

import os
import shutil
import tempfile
import unittest
from pathlib import Path

from test_kernel_dev_setup import REAL_TOOLS, SETUP_SH, run_setup


class TestKernelDevSetupSudo(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not SETUP_SH.is_file():
            raise unittest.SkipTest(f"missing script: {SETUP_SH}")
        missing = [tool for tool in REAL_TOOLS if not shutil.which(tool)]
        if missing:
            raise unittest.SkipTest(f"missing host tools: {', '.join(missing)}")
        cls.bash = shutil.which("bash")
        if not cls.bash:
            raise unittest.SkipTest("bash not available")

    @unittest.skipIf(
        os.name != "posix" or (hasattr(os, "geteuid") and os.geteuid() == 0),
        "Requires non-root POSIX permissions",
    )
    def test_missing_sudo_fails_before_package_install(self):
        """A non-root host without sudo must fail before Step 4."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc = run_setup(root, with_gcc=True, bash=self.bash, with_sudo=False)
            pkg_log_exists = (root / "pkg.log").exists()
            sudo_log_exists = (root / "sudo.log").exists()

        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, output)
        self.assertIn("Root privileges required for package installation", proc.stdout)
        self.assertIn("sudo not found", proc.stderr)
        self.assertIn("Run this script as root, or install sudo and re-run.", proc.stderr)
        self.assertNotIn("Please enter your sudo password when prompted.", output)
        self.assertNotIn("Installing common packages...", output)
        self.assertNotIn("Setup Complete", output)
        self.assertFalse(pkg_log_exists, "package manager must not run without sudo")
        self.assertFalse(sudo_log_exists, "sudo must not run when it is unavailable")

    @unittest.skipIf(
        os.name != "posix" or (hasattr(os, "geteuid") and os.geteuid() == 0),
        "Requires non-root POSIX permissions",
    )
    def test_sudo_present_keeps_prompt_and_installs(self):
        """A non-root host with sudo must keep the existing prompt and install flow."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc = run_setup(root, with_gcc=True, bash=self.bash, with_sudo=True)
            pkg_log = (root / "pkg.log").read_text() if (root / "pkg.log").exists() else ""
            sudo_log = (root / "sudo.log").read_text() if (root / "sudo.log").exists() else ""

        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, output)
        self.assertIn("Please enter your sudo password when prompted.", proc.stdout)
        self.assertIn("Common packages installed", proc.stdout)
        self.assertIn("Setup Complete", proc.stdout)
        self.assertIn("yum install", pkg_log)
        self.assertIn("yum install", sudo_log)

    @unittest.skipIf(os.name != "posix", "Requires POSIX shell semantics")
    def test_root_path_does_not_require_sudo(self):
        """Root execution must not require sudo on PATH."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc = run_setup(
                root,
                with_gcc=True,
                bash=self.bash,
                with_sudo=False,
                simulate_root=True,
            )
            pkg_log = (root / "pkg.log").read_text() if (root / "pkg.log").exists() else ""
            sudo_log_exists = (root / "sudo.log").exists()

        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, output)
        self.assertIn("Running as root", proc.stdout)
        self.assertNotIn("Please enter your sudo password when prompted.", output)
        self.assertIn("yum install", pkg_log)
        self.assertFalse(sudo_log_exists, "root path must not invoke sudo")


if __name__ == "__main__":
    unittest.main()
