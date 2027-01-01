#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Report fd 1 closed after startup in skill CLIs that guard stdout writes."""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parents[1]
CHECK_DOCS = ROOT / "others/anolisa-guide/scripts/check_docs.py"
KERNEL_VALIDATE = ROOT / "devops/kernel-dev/scripts/validate-docs.py"
COSH_VALIDATE = ROOT / "others/cosh-guide/scripts/validate-docs.py"

FD1_WRAPPER = (
    "import os, runpy, sys; os.close(1); sys.argv = sys.argv[1:]; "
    "runpy.run_path(sys.argv[0], run_name='__main__')"
)


def run_after_closing_fd1(
    script: Path, args: tuple[str, ...] = ()
) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-B", "-c", FD1_WRAPPER, str(script), *args],
        cwd=script.parent,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=15,
    )


def run_closed_stdout(
    script: Path, args: tuple[str, ...] = ()
) -> subprocess.CompletedProcess:
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    try:
        proc = subprocess.Popen(
            [sys.executable, "-B", str(script), *args],
            stdin=subprocess.DEVNULL,
            stdout=write_fd,
            stderr=subprocess.PIPE,
            cwd=script.parent,
        )
    finally:
        os.close(write_fd)
    _, err = proc.communicate(timeout=15)
    return subprocess.CompletedProcess(proc.args, proc.returncode, b"", err)


def run_captured(
    script: Path, args: tuple[str, ...] = ()
) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-B", str(script), *args],
        cwd=script.parent,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=15,
    )


class Fd1ClosedStdoutTests(unittest.TestCase):
    CASES = (
        ("docs selection", CHECK_DOCS, ("--help",)),
        ("kernel-dev docs validation result", KERNEL_VALIDATE, ("--help",)),
        ("cosh-guide validation result", COSH_VALIDATE, ("--help",)),
    )

    def assert_reported(self, result: subprocess.CompletedProcess, what: str) -> None:
        errors = result.stderr.decode("utf-8", "replace")
        self.assertEqual(result.returncode, 1, errors)
        self.assertEqual(errors.count("error: cannot write %s:" % what), 1, errors)
        self.assertNotIn("Traceback", errors)
        self.assertNotIn("Exception ignored", errors)

    @unittest.skipUnless(os.name == "posix", "closing stdout needs POSIX descriptors")
    def test_closed_pipe_reports_one_diagnostic(self) -> None:
        for what, script, args in self.CASES:
            with self.subTest(script=script.name, args=args):
                self.assert_reported(run_closed_stdout(script, args), what)

    @unittest.skipUnless(os.name == "posix", "closing stdout needs POSIX descriptors")
    def test_fd1_closed_after_startup_reports_one_diagnostic(self) -> None:
        for what, script, args in self.CASES:
            with self.subTest(script=script.name, args=args):
                self.assert_reported(run_after_closing_fd1(script, args), what)

    @unittest.skipUnless(os.name == "posix", "closing stdout needs POSIX descriptors")
    def test_cosh_validate_reports_once_without_arguments(self) -> None:
        result = run_after_closing_fd1(COSH_VALIDATE)
        self.assert_reported(result, "cosh-guide validation result")

    def test_help_still_prints_on_a_healthy_stdout(self) -> None:
        for _, script, args in self.CASES:
            with self.subTest(script=script.name, args=args):
                result = run_captured(script, args)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(b"usage", result.stdout.lower())
                self.assertEqual(result.stderr, b"")

    def test_cosh_validate_success_still_prints(self) -> None:
        result = run_captured(COSH_VALIDATE)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"cosh-guide references OK\n")
        self.assertEqual(result.stderr, b"")

    def test_kernel_dev_success_still_prints(self) -> None:
        result = run_captured(KERNEL_VALIDATE)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"kernel-dev docs commands OK\n")
        self.assertEqual(result.stderr, b"")

    def test_unknown_argument_keeps_usage_error_status(self) -> None:
        for _, script, _ in self.CASES:
            with self.subTest(script=script.name):
                result = run_captured(script, ("--definitely-unknown-option",))
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(result.stdout, b"")
                self.assertIn(b"usage", result.stderr.lower())

    @unittest.skipUnless(os.name == "posix", "closing stdout needs POSIX descriptors")
    def test_unknown_argument_with_closed_fd1_keeps_status_two(self) -> None:
        for _, script, _ in self.CASES:
            with self.subTest(script=script.name):
                result = run_after_closing_fd1(
                    script, ("--definitely-unknown-option",)
                )
                errors = result.stderr.decode("utf-8", "replace")
                self.assertEqual(result.returncode, 2, errors)
                self.assertNotIn("error: cannot write", errors)
                self.assertNotIn("Traceback", errors)
                self.assertNotIn("Exception ignored", errors)


if __name__ == "__main__":
    unittest.main()
