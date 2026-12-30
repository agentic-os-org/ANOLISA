#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""setup.sh must stop when uname itself fails before installing anything."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "devops" / "kernel-dev" / "scripts"
BASH = shutil.which("bash")


@unittest.skipUnless(BASH, "bash is required")
class SetupUnameFailureTests(unittest.TestCase):
    def _run(self, *, arch_rc: int = 0, release_rc: int = 0):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        bindir = root / "bin"
        bindir.mkdir()
        log = root / "commands.log"
        stub = (
            "#!/bin/sh\n"
            'printf "%s %s\\n" "$(basename "$0")" "$*" >> "$CMDS_LOG"\n'
            "exit 1\n"
        )
        stubs = {
            "uname": (
                "#!/bin/sh\n"
                'if [ "$1" = "-m" ]; then echo x86_64; exit "$ARCH_RC"; fi\n'
                'if [ "$1" = "-r" ]; then echo 6.6.102-5.alnx4.x86_64; exit "$RELEASE_RC"; fi\n'
                "echo unknown\n"
            ),
            **{n: stub for n in ("yum", "dnf", "apt-get", "sudo", "gcc", "make", "rpm", "dpkg-query")},
        }
        for name, text in stubs.items():
            (bindir / name).write_text(text, encoding="utf-8")
            (bindir / name).chmod(0o755)
        env = {
            "PATH": f"{bindir}:/usr/bin:/bin",
            "HOME": str(root),
            "LC_ALL": "C",
            "ARCH_RC": str(arch_rc),
            "RELEASE_RC": str(release_rc),
            "CMDS_LOG": str(log),
            "OS_RELEASE_FILE": str(root / "os-release"),
        }
        result = subprocess.run(
            [BASH, str(SCRIPTS / "setup.sh")],
            env=env,
            cwd=root,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        commands = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
        return result, commands

    def test_failed_release_probe_aborts_before_package_commands(self):
        result, commands = self._run(release_rc=7)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("failed to detect running kernel version (uname -r failed).", result.stderr)
        self.assertNotIn("Step 1: System Detection", result.stdout)
        self.assertNotIn("Setup Complete", result.stdout)
        self.assertEqual(commands, [])

    def test_failed_arch_probe_aborts_before_package_commands(self):
        result, commands = self._run(arch_rc=3)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("failed to detect machine architecture (uname -m failed).", result.stderr)
        self.assertNotIn("Step 1: System Detection", result.stdout)
        self.assertEqual(commands, [])

    def test_successful_probe_reaches_system_detection(self):
        result, _commands = self._run()
        self.assertIn("Step 1: System Detection", result.stdout)
        self.assertIn("Kernel:       6.6.102-5.alnx4.x86_64", result.stdout)
        self.assertNotIn("failed to detect", result.stderr)


if __name__ == "__main__":
    unittest.main()
