#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for the optional-field checks in validate_mcp.py."""
from __future__ import annotations

import importlib.util
import io
import sys
import unittest
from contextlib import redirect_stderr
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "setup-mcp"
    / "scripts"
    / "validate_mcp.py"
)


def load_module():
    spec = importlib.util.spec_from_file_location("validate_mcp_optional", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class OptionalFieldUnitTests(unittest.TestCase):
    def setUp(self):
        self.module = load_module()

    def check_timeout(self, value):
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            ok = self.module._check_timeout("demo", value)
        return ok, stderr.getvalue()

    def test_timeout_accepts_positive_finite_numbers(self):
        for value in (1, 1.5, 30000, 2147483647, 2147483647.0):
            with self.subTest(value=value):
                ok, stderr = self.check_timeout(value)
                self.assertTrue(ok)
                self.assertEqual(stderr, "")

    def test_timeout_rejects_non_numbers_and_booleans(self):
        for value in ("30s", True, False, None, [], {}, 1 + 0j):
            with self.subTest(value=value):
                ok, stderr = self.check_timeout(value)
                self.assertFalse(ok)
                self.assertIn("timeout must be a number of milliseconds", stderr)

    def test_timeout_rejects_non_finite_floats(self):
        for value in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=value):
                ok, stderr = self.check_timeout(value)
                self.assertFalse(ok)
                self.assertIn("timeout must be a finite number", stderr)

    def test_timeout_rejects_zero_negative_and_overflow(self):
        cases = (
            (0, "greater than 0"),
            (-1, "greater than 0"),
            (-0.5, "greater than 0"),
            (2147483648, "not exceed 2147483647"),
            (2147483647.5, "not exceed 2147483647"),
            (10**400, "not exceed 2147483647"),
        )
        for value, message in cases:
            with self.subTest(value=value):
                ok, stderr = self.check_timeout(value)
                self.assertFalse(ok)
                self.assertIn(message, stderr)

    def test_tool_list_accepts_string_arrays(self):
        for value in ([], ["read_file"], ["read_file", "write_file"], ["shell(ls)"]):
            with self.subTest(value=value):
                stderr = io.StringIO()
                with redirect_stderr(stderr):
                    ok = self.module._check_tool_list("demo", "includeTools", value)
                self.assertTrue(ok)
                self.assertEqual(stderr.getvalue(), "")

    def test_tool_list_rejects_non_arrays_and_non_string_entries(self):
        cases = (
            ("read_file", "must be an array of strings (got str)"),
            ({}, "must be an array of strings (got dict)"),
            (None, "must be an array of strings (got NoneType)"),
            (True, "must be an array of strings (got bool)"),
            ([1], "entry 1 must be a string (got int)"),
            (["ok", None], "entry 2 must be a string (got NoneType)"),
            ([True], "entry 1 must be a string (got bool)"),
        )
        for value, message in cases:
            with self.subTest(value=value):
                stderr = io.StringIO()
                with redirect_stderr(stderr):
                    ok = self.module._check_tool_list("demo", "excludeTools", value)
                self.assertFalse(ok)
                self.assertIn(message, stderr.getvalue())

    def test_optional_fields_accept_valid_and_null_values(self):
        configs = (
            {},
            {
                "timeout": None,
                "trust": None,
                "includeTools": None,
                "excludeTools": None,
            },
            {
                "timeout": 30000,
                "trust": True,
                "includeTools": ["a"],
                "excludeTools": ["b"],
            },
            {
                "timeout": 1.5,
                "trust": False,
                "includeTools": [],
                "excludeTools": [],
            },
        )
        for cfg in configs:
            with self.subTest(cfg=cfg):
                stderr = io.StringIO()
                with redirect_stderr(stderr):
                    ok = self.module._check_optional_fields("demo", cfg)
                self.assertTrue(ok)
                self.assertEqual(stderr.getvalue(), "")

    def test_optional_fields_report_every_invalid_field(self):
        cfg = {
            "timeout": "30s",
            "trust": "false",
            "includeTools": "read_file",
            "excludeTools": {},
        }
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            ok = self.module._check_optional_fields("demo", cfg)
        self.assertFalse(ok)
        text = stderr.getvalue()
        for expected in (
            "timeout must be a number",
            "trust must be a boolean",
            "includeTools must be an array of strings",
            "excludeTools must be an array of strings",
        ):
            self.assertIn(expected, text)

    def test_check_servers_rejects_bad_optional_fields(self):
        servers = {
            "good": {
                "command": "node",
                "timeout": 30000,
                "trust": False,
                "includeTools": ["read_file"],
                "excludeTools": ["write_file"],
            },
            "bad": {"url": "https://example.com/sse", "timeout": float("nan")},
        }
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            ok = self.module._check_servers(
                servers, warn_unsupported=False, check_args=True
            )
        self.assertFalse(ok)
        self.assertIn("ERROR: [bad] timeout must be a finite number", stderr.getvalue())
        self.assertNotIn("[good]", stderr.getvalue())

    def test_check_servers_rejects_empty_cwd_and_keeps_null(self):
        for cwd, accepted in (("", False), (None, True), ("./workspace", True)):
            with self.subTest(cwd=cwd):
                servers = {"demo": {"command": "node", "cwd": cwd}}
                stderr = io.StringIO()
                with redirect_stderr(stderr):
                    ok = self.module._check_servers(
                        servers, warn_unsupported=False, check_args=True
                    )
                self.assertEqual(ok, accepted)
                if accepted:
                    self.assertEqual(stderr.getvalue(), "")
                else:
                    self.assertIn(
                        "ERROR: [demo] cwd must not be empty", stderr.getvalue()
                    )


if __name__ == "__main__":
    unittest.main()
