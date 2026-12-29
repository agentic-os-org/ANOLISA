#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for malformed quotes and control bytes in os-release values."""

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


def run_helper(bash: str, helper: str, content: bytes, *args: str) -> subprocess.CompletedProcess[str]:
    with tempfile.TemporaryDirectory() as tmp:
        os_release = Path(tmp) / "os-release"
        os_release.write_bytes(content)
        script = (
            f'source "{PACKAGES_SH.as_posix()}"\n'
            f'{helper} "{os_release.as_posix()}" "$@"\n'
        )
        return subprocess.run(
            [bash, "-c", script, "bash", *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=60,
        )


class KernelDevOsReleaseQuoteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not PACKAGES_SH.is_file():
            raise unittest.SkipTest(f"missing library: {PACKAGES_SH}")
        cls.bash = shutil.which("bash")
        if not cls.bash:
            raise unittest.SkipTest("bash not available")

    def test_unclosed_quote_falls_back_to_name(self) -> None:
        proc = run_helper(
            self.bash,
            "read_alinux_os_name",
            b'ID=alinux\nNAME=AlinuxFallback\nPRETTY_NAME="Alinux 4\n',
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, b"AlinuxFallback\n")

    def test_stray_trailing_quote_falls_back_to_name(self) -> None:
        proc = run_helper(
            self.bash,
            "read_alinux_os_name",
            b'ID=alinux\nNAME=AlinuxFallback\nPRETTY_NAME=Alinux 4"\n',
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, b"AlinuxFallback\n")

    def test_control_bytes_in_display_name_are_not_printed(self) -> None:
        proc = run_helper(
            self.bash,
            "read_alinux_os_name",
            b'ID=alinux\nNAME=AlinuxFallback\nPRETTY_NAME="Alinux 4\x1b[31m"\n',
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, b"AlinuxFallback\n")
        self.assertNotIn(b"\x1b", proc.stdout + proc.stderr)

    def test_control_laden_name_is_not_an_alinux_marker(self) -> None:
        proc = run_helper(self.bash, "is_alinux_os_release", b'NAME="Alinux4\x1b[31m"\n')
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)

    def test_id_like_ids_separated_by_tabs_still_match(self) -> None:
        proc = run_helper(
            self.bash,
            "is_alinux_os_release",
            b'ID=custom\nID_LIKE="rhel\talnx4.0  fedora"\n',
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_valid_quoted_single_quoted_and_utf8_names_still_work(self) -> None:
        cases = (
            (b'PRETTY_NAME="Alibaba Cloud Linux 4"\n', "Alibaba Cloud Linux 4\n".encode("utf-8")),
            (b"PRETTY_NAME='Alibaba Cloud Linux 4'\n", b"Alibaba Cloud Linux 4\n"),
            (b'PRETTY_NAME="Alinux 4 \xe4\xb8\xad\xe6\x96\x87"\n', "Alinux 4 中文\n".encode("utf-8")),
        )
        for content, expected in cases:
            with self.subTest(content=content):
                proc = run_helper(self.bash, "read_alinux_os_name", content)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout, expected)

    def test_residual_quote_after_outer_pair_falls_back_to_name(self) -> None:
        cases = (
            b'ID=alinux\nNAME=AlinuxFallback\nPRETTY_NAME="Alinux4""\n',
            b'ID=alinux\nNAME=AlinuxFallback\nPRETTY_NAME="Alin"ux4"\n',
            b'ID=alinux\nNAME=AlinuxFallback\nPRETTY_NAME=""Alinux4""\n',
            b"ID=alinux\nNAME=AlinuxFallback\nPRETTY_NAME='Alinux4''\n",
        )
        for content in cases:
            with self.subTest(content=content):
                proc = run_helper(self.bash, "read_alinux_os_name", content)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout, b"AlinuxFallback\n")

    def test_cross_type_quotes_inside_outer_pair_still_work(self) -> None:
        cases = (
            (b"PRETTY_NAME='Alinux \"4\"'\n", b'Alinux "4"\n'),
            (b'PRETTY_NAME="Bob\'s Linux"\n', b"Bob's Linux\n"),
        )
        for content, expected in cases:
            with self.subTest(content=content):
                proc = run_helper(self.bash, "read_alinux_os_name", content)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout, expected)


if __name__ == "__main__":
    unittest.main(verbosity=2)
