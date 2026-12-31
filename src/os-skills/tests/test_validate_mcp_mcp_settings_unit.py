#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for the top-level mcp settings checks in validate_mcp.py."""

import importlib.util
import io
import sys
import unittest
from contextlib import redirect_stderr
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "ai" / "setup-mcp" / "scripts" / "validate_mcp.py"


def load_module():
    spec = importlib.util.spec_from_file_location("validate_mcp_mcp_settings", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class McpSettingsUnitTests(unittest.TestCase):
    def setUp(self):
        self.module = load_module()

    def check_settings(self, mcp):
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            ok = self.module._check_mcp_settings(mcp)
        return ok, stderr.getvalue()

    def check_list(self, field, value):
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            ok = self.module._check_mcp_list(field, value)
        return ok, stderr.getvalue()

    def check_command(self, value):
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            ok = self.module._check_mcp_server_command(value)
        return ok, stderr.getvalue()

    def test_mcp_settings_accepts_valid_and_null_values(self):
        cases = (
            None, {},
            {"allowed": ["a"], "excluded": ["b"], "serverCommand": "node x.js"},
            {"allowed": [], "excluded": []},
            {"allowed": None, "excluded": None, "serverCommand": None},
            {"serverCommand": ""},
            {"timeout": 30, "k": "v"},
        )
        for mcp in cases:
            with self.subTest(mcp=mcp):
                ok, stderr = self.check_settings(mcp)
                self.assertTrue(ok)
                self.assertEqual(stderr, "")

    def test_mcp_settings_rejects_non_object_values(self):
        for mcp in ("filesystem", [], 42, True, 1.5):
            with self.subTest(mcp=mcp):
                ok, stderr = self.check_settings(mcp)
                self.assertFalse(ok)
                self.assertIn("ERROR: mcp must be a JSON object (got %s)" % type(mcp).__name__, stderr)

    def test_mcp_settings_reports_every_invalid_field(self):
        ok, stderr = self.check_settings(
            {"allowed": "filesystem", "excluded": [1], "serverCommand": 42}
        )
        self.assertFalse(ok)
        for expected in (
            "ERROR: mcp.allowed must be an array of strings (got str)",
            "ERROR: mcp.excluded entry 1 must be a string (got int)",
            "ERROR: mcp.serverCommand must be a string (got int)",
        ):
            self.assertIn(expected, stderr)

    def test_mcp_list_accepts_string_arrays_and_null(self):
        for value in (None, [], ["a"], ["a", "b"], ["", "a b"]):
            with self.subTest(value=value):
                ok, stderr = self.check_list("allowed", value)
                self.assertTrue(ok)
                self.assertEqual(stderr, "")

    def test_mcp_list_rejects_non_arrays_and_non_string_entries(self):
        cases = (
            ("allowed", "a", "mcp.allowed must be an array of strings (got str)"),
            ("excluded", {}, "mcp.excluded must be an array of strings (got dict)"),
            ("allowed", 1, "mcp.allowed must be an array of strings (got int)"),
            ("excluded", True, "mcp.excluded must be an array of strings (got bool)"),
            ("allowed", [1], "mcp.allowed entry 1 must be a string (got int)"),
            ("excluded", ["ok", None], "mcp.excluded entry 2 must be a string (got NoneType)"),
            ("allowed", [True], "mcp.allowed entry 1 must be a string (got bool)"),
        )
        for field, value, message in cases:
            with self.subTest(field=field, value=value):
                ok, stderr = self.check_list(field, value)
                self.assertFalse(ok)
                self.assertIn("ERROR: " + message, stderr)

    def test_mcp_server_command_accepts_strings_and_null(self):
        for value in (None, "", "node", "node launcher.js", " node "):
            with self.subTest(value=value):
                ok, stderr = self.check_command(value)
                self.assertTrue(ok)
                self.assertEqual(stderr, "")

    def test_mcp_server_command_rejects_bad_values(self):
        cases = (
            (42, "mcp.serverCommand must be a string (got int)"),
            (True, "mcp.serverCommand must be a string (got bool)"),
            ([], "mcp.serverCommand must be a string (got list)"),
            ({}, "mcp.serverCommand must be a string (got dict)"),
            ("   ", "mcp.serverCommand must not be blank"),
            ("node\x00x", "mcp.serverCommand must not contain NUL"),
        )
        for value, message in cases:
            with self.subTest(value=value):
                ok, stderr = self.check_command(value)
                self.assertFalse(ok)
                self.assertIn("ERROR: " + message, stderr)

    def test_mcp_settings_does_not_echo_values(self):
        secret = "secret-token-value"
        cases = (
            {"allowed": secret}, {"excluded": [secret, 7]},
            {"serverCommand": [secret]}, {"serverCommand": secret + "\x00"},
        )
        for mcp in cases:
            with self.subTest(mcp=mcp):
                ok, stderr = self.check_settings(mcp)
                self.assertFalse(ok)
                self.assertNotIn(secret, stderr)


if __name__ == "__main__":
    unittest.main()
