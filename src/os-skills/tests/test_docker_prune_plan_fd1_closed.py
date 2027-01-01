#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Report fd 1 closed after startup in the Docker prune planner."""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parents[1]
DOCKER_PRUNE = ROOT / "devops/docker-admin/scripts/docker_prune_plan.py"

FD1_WRAPPER = (
    "import os, runpy, sys; os.close(1); sys.argv = sys.argv[1:]; "
    "runpy.run_path(sys.argv[0], run_name='__main__')"
)


def run_after_closing_fd1(script: Path, args: tuple[str, ...]) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-B", "-c", FD1_WRAPPER, str(script), *args],
        cwd=script.parent,
        capture_output=True,
        timeout=60,
    )


def run_closed_stdout(script: Path, args: tuple[str, ...]) -> subprocess.CompletedProcess:
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    try:
        proc = subprocess.Popen(
            [sys.executable, "-B", str(script), *args],
            cwd=script.parent,
            stdout=write_fd,
            stderr=subprocess.PIPE,
        )
    finally:
        os.close(write_fd)
    _, err = proc.communicate(timeout=60)
    return subprocess.CompletedProcess(proc.args, proc.returncode, b"", err)


def run_with_fd1_closed_at_startup(
    script: Path, args: tuple[str, ...]
) -> subprocess.CompletedProcess:
    proc = subprocess.Popen(
        [sys.executable, "-B", str(script), *args],
        cwd=script.parent,
        stderr=subprocess.PIPE,
        preexec_fn=lambda: os.close(1),
    )
    _, err = proc.communicate(timeout=60)
    return subprocess.CompletedProcess(proc.args, proc.returncode, b"", err)


def run_captured(script: Path, args: tuple[str, ...] = ()) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-B", str(script), *args],
        cwd=script.parent,
        capture_output=True,
        timeout=60,
    )


class DockerPrunePlanFd1ClosedTests(unittest.TestCase):
    CASES = (
        ("--help",),
        ("--until", "24h"),
        ("--until", "24h", "--volumes"),
    )

    def assert_reported(self, result: subprocess.CompletedProcess, diagnostic: str) -> None:
        errors = result.stderr.decode("utf-8", "replace")
        self.assertEqual(result.returncode, 1, errors)
        self.assertEqual(errors.count(diagnostic), 1, errors)
        self.assertNotIn("Traceback", errors)
        self.assertNotIn("Exception ignored", errors)

    @unittest.skipUnless(os.name == "posix", "closing stdout needs POSIX descriptors")
    def test_closed_pipe_reports_one_diagnostic(self) -> None:
        for args in self.CASES:
            with self.subTest(args=args):
                self.assert_reported(
                    run_closed_stdout(DOCKER_PRUNE, args),
                    "error: cannot write prune plan:",
                )

    @unittest.skipUnless(os.name == "posix", "closing stdout needs POSIX descriptors")
    def test_fd1_closed_after_startup_reports_one_diagnostic(self) -> None:
        for args in self.CASES:
            with self.subTest(args=args):
                self.assert_reported(
                    run_after_closing_fd1(DOCKER_PRUNE, args),
                    "error: cannot write prune plan:",
                )

    @unittest.skipUnless(os.name == "posix", "closing stdout needs POSIX descriptors")
    def test_fd1_closed_at_startup_reports_one_diagnostic(self) -> None:
        for args in ((),) + self.CASES:
            with self.subTest(args=args):
                result = run_with_fd1_closed_at_startup(DOCKER_PRUNE, args)
                self.assert_reported(result, "error: cannot write prune plan:")
                self.assertNotIn(b"usage:", result.stderr.lower())

    @unittest.skipUnless(os.name == "posix", "closing stdout needs POSIX descriptors")
    def test_usage_and_validation_errors_with_fd1_closed_at_startup_keep_status_two(
        self,
    ) -> None:
        for args in (("--definitely-unknown-option",), ("--until", "not-a-cutoff")):
            with self.subTest(args=args):
                result = run_with_fd1_closed_at_startup(DOCKER_PRUNE, args)
                errors = result.stderr.decode("utf-8", "replace")
                self.assertEqual(result.returncode, 2, errors)
                self.assertNotIn("cannot write", errors)
                self.assertNotIn("Traceback", errors)
                self.assertNotIn("Exception ignored", errors)

    def test_help_still_prints_on_a_healthy_stdout(self) -> None:
        result = run_captured(DOCKER_PRUNE, ("--help",))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b"usage", result.stdout.lower())
        self.assertEqual(result.stderr, b"")

    def test_prune_plan_still_prints_on_a_healthy_stdout(self) -> None:
        result = run_captured(DOCKER_PRUNE, ("--until", "24h"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b"docker system df", result.stdout)
        self.assertEqual(result.stderr, b"")

    def test_volumes_plan_still_prints_volume_commands(self) -> None:
        result = run_captured(DOCKER_PRUNE, ("--until", "24h", "--volumes"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b"docker volume ls --format", result.stdout)
        self.assertEqual(result.stderr, b"")

    def test_usage_error_still_exits_two(self) -> None:
        result = run_captured(DOCKER_PRUNE, ("--definitely-unknown-option",))
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(result.stdout, b"")
        self.assertIn(b"usage", result.stderr.lower())

    @unittest.skipUnless(os.name == "posix", "closing stdout needs POSIX descriptors")
    def test_unknown_argument_with_closed_fd1_keeps_status_two(self) -> None:
        result = run_after_closing_fd1(DOCKER_PRUNE, ("--definitely-unknown-option",))
        errors = result.stderr.decode("utf-8", "replace")
        self.assertEqual(result.returncode, 2, errors)
        self.assertNotIn("cannot write", errors)
        self.assertNotIn("Traceback", errors)
        self.assertNotIn("Exception ignored", errors)


if __name__ == "__main__":
    unittest.main()
