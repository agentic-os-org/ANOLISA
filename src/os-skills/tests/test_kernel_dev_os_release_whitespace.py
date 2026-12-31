#!/usr/bin/env python3
"""Regression tests for whitespace after = in kernel-dev os-release parsing.

packages.sh trimmed whitespace before the key and after the value, but not
between = and the value. NAME= Alinux4 and PRETTY_NAME= "Alinux4" therefore
returned a leading space (and kept quotes) from read_alinux_os_name.
"""

from __future__ import annotations

import shlex
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

PACKAGES_SH = (
    Path(__file__).resolve().parents[1]
    / "devops"
    / "kernel-dev"
    / "scripts"
    / "packages.sh"
)


class TestKernelDevOsReleaseWhitespace(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bash = shutil.which("bash")
        if not cls.bash:
            raise unittest.SkipTest("bash not available")

    def _run(self, body: str, os_release: str) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "os-release"
            path.write_text(os_release, encoding="utf-8")
            script = (
                f"source {shlex.quote(str(PACKAGES_SH))}; "
                f"f={shlex.quote(str(path))}; "
                + body
            )
            return subprocess.run(
                [self.bash, "-c", script],
                capture_output=True,
                text=True,
                timeout=10,
            )

    def test_unquoted_value_leading_space_is_trimmed(self) -> None:
        proc = self._run('read_alinux_os_name "$f"', "NAME= Alinux4\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "Alinux4\n")

    def test_double_quoted_value_leading_space_is_trimmed(self) -> None:
        proc = self._run('read_alinux_os_name "$f"', 'PRETTY_NAME= "Alinux4"\n')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "Alinux4\n")

    def test_single_quoted_value_leading_space_is_trimmed(self) -> None:
        proc = self._run('read_alinux_os_name "$f"', "NAME= 'Alinux4'\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "Alinux4\n")

    def test_trailing_space_after_quoted_value_is_trimmed(self) -> None:
        proc = self._run('read_alinux_os_name "$f"', 'NAME="Alinux4"   \n')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "Alinux4\n")

    def test_whitespace_only_value_is_rejected(self) -> None:
        proc = self._run('read_os_release_field "$f" NAME', "NAME=   \n")
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout, "")

    def test_identity_check_accepts_whitespace_after_equals(self) -> None:
        proc = self._run('is_alinux_os_release "$f" && echo yes', "ID= alinux\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "yes\n")


if __name__ == "__main__":
    unittest.main(verbosity=2)
