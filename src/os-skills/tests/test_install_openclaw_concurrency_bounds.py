#!/usr/bin/env python3
"""Regression tests for OpenClaw concurrency flag bounds."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.dont_write_bytecode = True
SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai/install-openclaw/scripts/install_openclaw.py"
)


def _load_installer():
    spec = importlib.util.spec_from_file_location(
        "install_openclaw_concurrency_bounds", SCRIPT
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class TestOpenClawConcurrencyBounds(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.ioc = _load_installer()

    def _parse_args(self, *extra_argv: str):
        argv = ["install_openclaw.py", *extra_argv]
        with patch.object(sys, "argv", argv), patch.dict(os.environ, {}, clear=True):
            return self.ioc.parse_args()

    def _parse_error(self, *extra_argv: str) -> str:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as raised:
            self._parse_args(*extra_argv)
        self.assertEqual(raised.exception.code, 2)
        return stderr.getvalue()

    def test_defaults_and_positive_bounds_are_accepted(self) -> None:
        defaults = self._parse_args()
        self.assertEqual(defaults.max_concurrent, 4)
        self.assertEqual(defaults.subagent_max_concurrent, 8)

        lower = self._parse_args(
            "--api-key", "sk-test-placeholder",
            "--max-concurrent", "1",
            "--subagent-max-concurrent", "1",
        )
        with patch.dict(os.environ, {}, clear=True):
            config, _ = self.ioc.build_config(lower)
        self.assertEqual(config["agents"]["defaults"]["maxConcurrent"], 1)
        self.assertEqual(config["agents"]["defaults"]["subagents"]["maxConcurrent"], 1)

    def test_parse_args_rejects_non_positive_concurrency_values(self) -> None:
        for flag in ("--max-concurrent", "--subagent-max-concurrent"):
            for bad_value in ("0", "-1", "-5"):
                with self.subTest(flag=flag, value=bad_value):
                    self.assertIn(
                        f"{flag} must be a positive integer, got {bad_value}",
                        self._parse_error(flag, bad_value),
                    )

    def test_build_config_rejects_non_positive_direct_caller_values(self) -> None:
        for attr, flag in (
            ("max_concurrent", "--max-concurrent"),
            ("subagent_max_concurrent", "--subagent-max-concurrent"),
        ):
            for bad_value in (0, -1, True):
                with self.subTest(attr=attr, value=bad_value):
                    args = self._parse_args("--api-key", "sk-test-placeholder")
                    setattr(args, attr, bad_value)
                    with patch.dict(os.environ, {}, clear=True), self.assertRaises(SystemExit) as raised:
                        self.ioc.build_config(args)
                    self.assertIn(flag, str(raised.exception))

    def test_cli_exits_with_usage_error_before_doing_work(self) -> None:
        for extra in (("--max-concurrent", "0"), ("--subagent-max-concurrent", "-5")):
            with self.subTest(extra=extra):
                result = subprocess.run(
                    [sys.executable, "-B", str(SCRIPT), *extra],
                    env={"PATH": os.defpath, "PYTHONUTF8": "1"},
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=30,
                )
                self.assertEqual(result.returncode, 2)
                self.assertIn("usage: install_openclaw.py", result.stderr)
                self.assertNotIn("Dependency precheck", result.stdout)


if __name__ == "__main__":
    raise SystemExit(unittest.main())
