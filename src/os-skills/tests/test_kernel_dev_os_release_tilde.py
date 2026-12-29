#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Tilde-prefixed OS_RELEASE_FILE overrides must resolve against HOME."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "devops" / "kernel-dev" / "scripts"
BASH = shutil.which("bash")


@unittest.skipUnless(BASH, "requires bash")
class KernelDevOsReleaseTildeTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.release = self.root / "os-release"
        self.env = {"PATH": str(self.root), "LC_ALL": "C", "HOME": str(self.root)}

    def stub_rpm_host(self) -> None:
        (self.root / "dirname").symlink_to(shutil.which("dirname"))
        for tool, output in (("uname", "x86_64"), ("rpm", "1.0"), ("gcc", "gcc 12")):
            path = self.root / tool
            path.write_text(f"#!/bin/sh\necho '{output}'\n", encoding="utf-8")
            path.chmod(0o755)
        (self.root / "Makefile").touch()

    def run_script(self, script, env: dict) -> subprocess.CompletedProcess:
        return subprocess.run(
            [BASH, "--noprofile", "--norc", str(script)],
            cwd=self.root,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
        )

    def test_check_env_resolves_tilde_os_release(self) -> None:
        self.stub_rpm_host()
        self.release.write_text('ID=alinux\nPRETTY_NAME="Alinux4 test"\n', encoding="utf-8")
        env = dict(self.env, OS_RELEASE_FILE="~/os-release", KERNEL_BUILD_DIR=str(self.root))
        result = self.run_script(SCRIPTS / "check-env.sh", env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Alinux4 test", result.stdout)
        self.assertNotIn("Not Alinux4 system", result.stdout)

    def test_verify_env_resolves_tilde_os_release(self) -> None:
        self.stub_rpm_host()
        self.release.write_text('ID=alinux\nPRETTY_NAME="Alinux4 test"\n', encoding="utf-8")
        env = dict(self.env, OS_RELEASE_FILE="~/os-release", KERNEL_BUILD_DIR=str(self.root))
        result = self.run_script(SCRIPTS / "verify-env.sh", env)
        self.assertIn("Alinux4 test", result.stdout)
        self.assertNotIn("Not Alinux4 system", result.stdout)

    def test_setup_resolves_tilde_os_release(self) -> None:
        self.stub_rpm_host()
        shutil.copy(SCRIPTS / "packages.sh", self.root)
        shutil.copy(SCRIPTS / "setup.sh", self.root / "setup.sh")
        self.release.write_text('ID=alinux\nPRETTY_NAME="Alinux4 test"\n', encoding="utf-8")
        env = dict(self.env, OS_RELEASE_FILE="~/os-release", KERNEL_BUILD_DIR=str(self.root))
        result = self.run_script(self.root / "setup.sh", env)
        self.assertIn("Alinux4 test", result.stdout)
        self.assertNotIn("Not Alinux4 system", result.stdout)

    def test_bare_and_named_user_tilde_do_not_select_a_release_file(self) -> None:
        self.stub_rpm_host()
        self.release.write_text("ID=alinux\n", encoding="utf-8")
        base = dict(self.env, KERNEL_BUILD_DIR=str(self.root))
        for label, value in (("bare tilde", "~"), ("named user", "~other/os-release")):
            with self.subTest(case=label):
                result = self.run_script(SCRIPTS / "check-env.sh", dict(base, OS_RELEASE_FILE=value))
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("Not Alinux4 system", result.stdout)

    def test_missing_home_keeps_tilde_override_relative(self) -> None:
        self.stub_rpm_host()
        self.release.write_text("ID=alinux\n", encoding="utf-8")
        env = dict(self.env, OS_RELEASE_FILE="~/os-release", KERNEL_BUILD_DIR=str(self.root))
        env.pop("HOME")
        result = self.run_script(SCRIPTS / "check-env.sh", env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Not Alinux4 system", result.stdout)


if __name__ == "__main__":
    unittest.main()
