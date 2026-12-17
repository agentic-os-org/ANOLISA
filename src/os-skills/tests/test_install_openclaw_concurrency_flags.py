# SPDX-License-Identifier: Apache-2.0
"""Exercise the OpenClaw installer concurrency CLI without side effects."""
import contextlib
import importlib.util
import io
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

INSTALLER = (
    Path(__file__).resolve().parents[1] / "ai/install-openclaw/scripts/install_openclaw.py"
)


class OpenClawConcurrencyFlagsTests(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("installer", INSTALLER)
        self.installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.installer)

    def precheck(self, *flags):
        stderr = io.StringIO()
        rc = 0
        with (
            contextlib.redirect_stderr(stderr),
            patch.object(sys, "argv", [str(INSTALLER), "--precheck-only", *flags]),
            patch.object(self.installer, "dependency_precheck") as dependency_precheck,
            patch.object(self.installer, "print_api_key_guidance"),
            patch.object(
                self.installer.subprocess, "run",
                side_effect=AssertionError("no subprocesses in parser tests"),
            ),
        ):
            try:
                self.installer.main()
            except SystemExit as exc:
                rc = exc.code
        args = dependency_precheck.call_args.args[0] if dependency_precheck.called else None
        return rc, stderr.getvalue(), args

    def test_nonpositive_limits_fail_before_precheck(self):
        for flag in ("--max-concurrent", "--subagent-max-concurrent"):
            for value in ("0", "-2"):
                with self.subTest(flag=flag, value=value):
                    rc, stderr, args = self.precheck(flag, value)
                    self.assertEqual(rc, 2, stderr)
                    self.assertIsNone(args)
                    self.assertIn(flag, stderr)
                    self.assertIn("positive integer", stderr)

    def test_defaults_and_positive_limits_are_unchanged(self):
        for flags, expected in (
            ((), (4, 8)),
            (("--max-concurrent", "1", "--subagent-max-concurrent", "1"), (1, 1)),
            (("--max-concurrent", "7", "--subagent-max-concurrent", "9"), (7, 9)),
        ):
            with self.subTest(flags=flags):
                rc, stderr, args = self.precheck(*flags)
                self.assertEqual(rc, 0, stderr)
                self.assertEqual(
                    (args.max_concurrent, args.subagent_max_concurrent), expected
                )


if __name__ == "__main__":
    unittest.main()
