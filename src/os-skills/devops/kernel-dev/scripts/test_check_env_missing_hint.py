#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Tests for the missing-dependency summary in check-env.sh.

Regression test for #5505: the absent kernel build directory was appended to the
same MISSING array as the packages, so the remediation the script printed was a
single `sudo yum install -y … kernel-build-dir …`. On a dnf-based host one
unknown name fails the whole transaction ("No match for argument"), so none of
the genuinely missing packages were installed either.

`uname` and `rpm` are stubbed on PATH, so the cases need neither an Alinux host
nor root: the check runs on any machine and the build directory is always absent
for the fake kernel release.

Usage: python3 src/os-skills/devops/kernel-dev/scripts/test_check_env_missing_hint.py
"""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("check-env.sh")
FAKE_KERNEL = "9.9.9-fake"

UNAME_STUB = """#!/bin/sh
case "$1" in
  -m) echo x86_64 ;;
  -r) echo %s ;;
  *) echo Linux ;;
esac
""" % FAKE_KERNEL

# Installed, unless the queried package is listed in RPM_MISSING.
RPM_STUB = """#!/bin/sh
for arg in "$@"; do
  case "$arg" in -*) continue ;; esac
  case " $RPM_MISSING " in *" $arg "*) exit 1 ;; esac
done
case "$*" in *--qf*) echo "1.0" ;; esac
exit 0
"""


class CheckEnvMissingHintTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.stubs = self.root / "bin"
        self.stubs.mkdir()
        for name, body in (("uname", UNAME_STUB), ("rpm", RPM_STUB)):
            path = self.stubs / name
            path.write_text(body, encoding="utf-8")
            path.chmod(0o755)

        for tool in ("bash", "dirname", "grep", "cut", "head"):
            (self.stubs / tool).symlink_to(shutil.which(tool))

    def run_check(self, missing=""):
        env = dict(os.environ)
        env["RPM_MISSING"] = missing
        env["PATH"] = str(self.stubs)
        result = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True)
        return result, result.stdout + result.stderr

    @staticmethod
    def install_lines(output):
        return [line.strip() for line in output.splitlines()
                if line.strip().startswith("sudo yum install -y")]

    def test_the_install_hint_lists_only_real_packages(self):
        result, output = self.run_check(missing="gcc make")
        self.assertEqual(result.returncode, 1, "a host missing packages is not ready")

        lines = self.install_lines(output)
        self.assertTrue(lines, "the summary must still tell the operator what to install")
        joined = " ".join(lines)
        self.assertIn("gcc", joined)
        self.assertIn("make", joined)
        self.assertNotIn("kernel-build-dir", output,
                         "a pseudo-package in the command makes dnf fail the whole transaction")

    def test_a_missing_build_directory_does_not_masquerade_as_a_package(self):
        result, output = self.run_check(missing="")
        self.assertEqual(result.returncode, 1,
                         "an absent build directory is not a ready environment either")

        self.assertNotIn("kernel-build-dir", output)
        self.assertIn(f"kernel-devel-{FAKE_KERNEL}", output,
                      "the hint must name the package that creates the directory")
        for line in self.install_lines(output):
            self.assertNotIn("gcc", line,
                             "with every package installed there is nothing else to install")

    def test_a_package_and_the_directory_are_reported_separately(self):
        result, output = self.run_check(missing="gcc")
        self.assertEqual(result.returncode, 1)

        lines = self.install_lines(output)
        self.assertIn("sudo yum install -y gcc", lines)
        # The -devel package reports itself as installed while the directory it
        # should have created is absent, so the directory needs its own line.
        self.assertIn(f"sudo yum install -y kernel-devel-{FAKE_KERNEL}", lines)
        self.assertNotIn("kernel-build-dir", output)

    def test_missing_kernel_devel_and_directory_are_not_repeated(self):
        result, output = self.run_check(missing=f"kernel-devel-{FAKE_KERNEL}")
        self.assertEqual(result.returncode, 1)

        lines = self.install_lines(output)
        self.assertEqual(
            lines.count(f"sudo yum install -y kernel-devel-{FAKE_KERNEL}"), 1
        )
        self.assertIn("the build directory", output)

    def test_invalid_kernel_build_dir_skips_package_install_hint(self):
        env = dict(os.environ)
        env["RPM_MISSING"] = ""
        env["PATH"] = str(self.stubs)
        env["KERNEL_BUILD_DIR"] = "/tmp/bad\rdir"
        result = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True)
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 1)
        self.assertIn("contains control characters", output)
        self.assertNotIn("To install missing packages", output)
        self.assertEqual(self.install_lines(output), [])

    def write_gcc_stub(self, body):
        path = self.stubs / "gcc"
        path.write_text(body, encoding="utf-8")
        path.chmod(0o755)

    @staticmethod
    def compiler_section(output):
        return output.split("Compiler Information:", 1)[1].split("  Summary", 1)[0]

    def test_old_gcc_prints_failure_under_compiler_information(self):
        self.write_gcc_stub(
            "#!/bin/sh\n"
            "echo 'gcc (Ubuntu 9.5.0-1ubuntu1~22.04) 9.5.0'\n"
        )
        result, output = self.run_check()
        self.assertEqual(result.returncode, 1)
        section = self.compiler_section(output)
        self.assertIn("✗", section)
        self.assertIn(
            "GCC >= 10.0 required: gcc (Ubuntu 9.5.0-1ubuntu1~22.04) 9.5.0",
            section,
        )

    def test_old_gcc_banner_with_backslash_escape_is_printed_literally(self):
        self.write_gcc_stub(
            "#!/bin/sh\n"
            "printf '%s\\n' 'gcc (stub) 9.5.0 \\033[31mred'\n"
        )
        result, output = self.run_check()
        self.assertEqual(result.returncode, 1)
        section = self.compiler_section(output)
        self.assertIn(r"\033[31m", section)
        self.assertNotIn("\x1b[31m", section)

    def test_failed_gcc_probe_prints_failure_under_compiler_information(self):
        self.write_gcc_stub("#!/bin/sh\nexit 1\n")
        result, output = self.run_check()
        self.assertEqual(result.returncode, 1)
        section = self.compiler_section(output)
        self.assertIn("✗", section)
        self.assertIn("gcc --version failed", section)


if __name__ == "__main__":
    unittest.main(verbosity=2)
