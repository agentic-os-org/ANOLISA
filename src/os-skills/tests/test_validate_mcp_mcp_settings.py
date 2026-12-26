#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Check that validate_mcp.py rejects unusable top-level mcp settings.

Copilot Shell reads settings.mcp.allowed and settings.mcp.excluded with
.filter(Boolean), so a truthy non-array value throws TypeError during
startup. mcp.serverCommand is parsed by shell-quote and spawned, so a
non-string, blank or NUL value cannot start the configured server.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ai" / "setup-mcp" / "scripts" / "validate_mcp.py"


class McpSettingsCheckTests(unittest.TestCase):
    @staticmethod
    def run_cli(*args):
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            capture_output=True, text=True, encoding="utf-8",
            env={**os.environ, "PYTHONUTF8": "1"}, check=False,
        )

    def run_check(self, mcp, servers=None):
        if servers is None:
            servers = {"demo": {"command": "node"}}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            payload = {"mcpServers": servers}
            if mcp is not ...:
                payload["mcp"] = mcp
            path.write_text(json.dumps(payload), encoding="utf-8")
            return self.run_cli("--check", str(path))

    def test_check_rejects_non_array_allowed_and_excluded(self):
        cases = (
            ("allowed", "filesystem", "str"), ("allowed", {}, "dict"),
            ("allowed", 1, "int"), ("allowed", True, "bool"),
            ("excluded", "risky", "str"), ("excluded", {"a": 1}, "dict"),
            ("excluded", 0, "int"), ("excluded", False, "bool"),
        )
        for field, value, type_name in cases:
            with self.subTest(field=field, value=value):
                result = self.run_check({field: value})
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(
                    "ERROR: mcp.%s must be an array of strings (got %s)" % (field, type_name),
                    result.stderr,
                )
                self.assertNotIn("OK:", result.stdout)
                self.assertNotIn("Traceback", result.stderr)

    def test_check_rejects_non_string_list_entries(self):
        cases = (
            ("allowed", ["ok", 1], "entry 2", "int"),
            ("allowed", [None], "entry 1", "NoneType"),
            ("excluded", [True], "entry 1", "bool"),
            ("excluded", ["ok", {}], "entry 2", "dict"),
        )
        for field, value, entry, type_name in cases:
            with self.subTest(field=field, value=value):
                result = self.run_check({field: value})
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(
                    "ERROR: mcp.%s %s must be a string (got %s)" % (field, entry, type_name),
                    result.stderr,
                )
                self.assertNotIn("OK:", result.stdout)

    def test_check_rejects_unusable_server_command(self):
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
                result = self.run_check({"serverCommand": value})
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("ERROR: " + message, result.stderr)
                self.assertNotIn("OK:", result.stdout)
                self.assertNotIn("Traceback", result.stderr)

    def test_check_rejects_non_object_mcp(self):
        for value, type_name in (([], "list"), ("filesystem", "str"), (42, "int"), (True, "bool")):
            with self.subTest(value=value):
                result = self.run_check(value)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("ERROR: mcp must be a JSON object (got %s)" % type_name, result.stderr)
                self.assertNotIn("OK:", result.stdout)

    def test_check_accepts_valid_mcp_settings(self):
        cases = (
            {"allowed": ["filesystem"], "excluded": ["risky"], "serverCommand": "node launcher.js"},
            {"allowed": [], "excluded": []},
            {"allowed": None, "excluded": None, "serverCommand": None},
            {"serverCommand": ""},
            {"timeout": 30, "k": "v"},
            None,
        )
        for mcp in cases:
            with self.subTest(mcp=mcp):
                result = self.run_check(mcp)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("OK: 1 server(s)", result.stdout)
                self.assertEqual(result.stderr, "")

    def test_check_reports_mcp_and_server_errors_together(self):
        result = self.run_check(
            {"allowed": "filesystem", "serverCommand": 42}, servers={"bad": {"url": ""}}
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("ERROR: [bad] url", result.stderr)
        self.assertIn("ERROR: mcp.allowed", result.stderr)
        self.assertIn("ERROR: mcp.serverCommand", result.stderr)
        self.assertNotIn("OK:", result.stdout)

    def test_check_without_servers_still_validates_mcp(self):
        bad = self.run_check({"allowed": "filesystem"}, servers={})
        self.assertEqual(bad.returncode, 1, bad.stderr)
        self.assertIn("ERROR: mcp.allowed", bad.stderr)
        self.assertNotIn("No mcpServers", bad.stdout)

        good = self.run_check({"allowed": ["filesystem"]}, servers={})
        self.assertEqual(good.returncode, 0, good.stderr)
        self.assertIn("No mcpServers", good.stdout)
        self.assertEqual(good.stderr, "")

    def test_check_diagnostics_do_not_echo_mcp_values(self):
        secret = "secret-token-value"
        cases = (
            {"allowed": secret}, {"excluded": [secret, 7]},
            {"serverCommand": [secret]}, {"serverCommand": secret + "\x00"},
        )
        for mcp in cases:
            with self.subTest(mcp=mcp):
                result = self.run_check(mcp)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertNotIn(secret, result.stderr)
                self.assertNotIn(secret, result.stdout)


if __name__ == "__main__":
    unittest.main()
