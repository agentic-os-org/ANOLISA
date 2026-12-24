#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Tests that install-deps.sh fails when the kernel build directory is absent.

Regression test: the installer printed "Installation Complete!" and
"You can now compile kernel modules." with exit 0 even when
/lib/modules/<release>/build did not exist, while check-env.sh, setup.sh
and verify-env.sh all treat that state as a failure.

`uname` and `yum` are stubbed and the run happens in a user namespace so
the script's root check passes without touching the host. The fake kernel
release has no /lib/modules entry, so the build directory is always
missing.

Usage: python3 src/os-skills/tests/test_install_deps_missing_build_dir.py
"""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "devops"
    / "kernel-dev"
    / "scripts"
    / "install-deps.sh"
)
FAKE_KERNEL = "9.9.9-fake"

UNAME_STUB = """#!/bin/sh
case "$1" in
  -m) echo x86_64 ;;
  -r) echo %s ;;
  *) echo Linux ;;
esac
""" % FAKE_KERNEL

YUM_STUB = """#!/bin/sh
exit 0
"""


def user_namespaces_available() -> bool:
    if shutil.which("unshare") is None:
        return False
    probe = subprocess.run(["unshare", "-r", "true"], capture_output=True)
    return probe.returncode == 0


@unittest.skipUnless(
    user_namespaces_available(), "requires user namespaces (unshare -r)"
)
class InstallDepsBuildDirTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.stubs = self.root / "bin"
        self.stubs.mkdir()
        for name, body in (("uname", UNAME_STUB), ("yum", YUM_STUB)):
            path = self.stubs / name
            path.write_text(body, encoding="utf-8")
            path.chmod(0o755)

        for tool in ("unshare", "bash", "dirname"):
            (self.stubs / tool).symlink_to(shutil.which(tool))

    def run_install(self):
        env = dict(os.environ)
        env["PATH"] = str(self.stubs)
        return subprocess.run(
            ["unshare", "-r", "bash", str(SCRIPT)],
            env=env,
            capture_output=True,
            text=True,
        )

    def test_missing_build_directory_fails(self):
        result = self.run_install()
        output = result.stdout + result.stderr

        self.assertNotEqual(result.returncode, 0, output)
        self.assertIn("Installation Incomplete", output)
        self.assertNotIn("Installation Complete!", output)
        self.assertNotIn("You can now compile kernel modules", output)
        self.assertIn(f"/lib/modules/{FAKE_KERNEL}/build", output)


if __name__ == "__main__":
    unittest.main()
