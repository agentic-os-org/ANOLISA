#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Check the real MCP validation command's transport diagnostics and exit code."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai" / "setup-mcp" / "scripts" / "validate_mcp.py"
)


class TransportValidationTests(unittest.TestCase):
    def run_check(self, servers):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            path.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")
            return subprocess.run(
                [sys.executable, str(SCRIPT), "--check", str(path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                env={**os.environ, "PYTHONUTF8": "1"},
                check=False,
            )

    def test_invalid_transport_values_fail(self):
        for field in ("command", "httpUrl", "url"):
            for value in (None, "", " \t", 123, False, [], {}):
                with self.subTest(field=field, value=value):
                    result = self.run_check({"example": {field: value}})
                    self.assertEqual(result.returncode, 1)
                    self.assertIn(
                        f"ERROR: [example] {field} must be a non-empty string",
                        result.stderr,
                    )
                    self.assertNotIn("OK:", result.stdout)

    def test_documented_transport_forms_pass(self):
        for config in (
            {"command": "npx", "args": ["-y", "example-server"]},
            {"httpUrl": "https://mcp.example.com/v1"},
            {"url": "http://localhost:8080/sse"},
        ):
            with self.subTest(config=config):
                result = self.run_check({"example": config})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("OK: 1 server(s)", result.stdout)

    def test_missing_transport_still_fails(self):
        result = self.run_check({"example": {"args": []}})
        self.assertEqual(result.returncode, 1)
        self.assertIn("ERROR: [example] missing transport", result.stderr)

    def test_multiple_transports_still_fail(self):
        result = self.run_check({"example": {"command": "npx", "url": "https://example.com"}})
        self.assertEqual(result.returncode, 1)
        self.assertIn("ERROR: [example] has multiple transport fields", result.stderr)

    def test_reports_only_invalid_server(self):
        result = self.run_check({"good": {"command": "npx"}, "bad": {"url": ""}})
        self.assertEqual(result.returncode, 1)
        self.assertIn("ERROR: [bad] url must be a non-empty string", result.stderr)
        self.assertNotIn("[good]", result.stderr)

    def test_reports_all_invalid_servers_in_one_check(self) -> None:
        result = self.run_check(
            {
                "local": {"command": None},
                "remote": {"httpUrl": " "},
                "working": {"url": "https://example.com/sse"},
            }
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("ERROR: [local] command must be a non-empty string", result.stderr)
        self.assertIn("ERROR: [remote] httpUrl must be a non-empty string", result.stderr)
        self.assertNotIn("[working]", result.stderr)
        self.assertNotIn("OK:", result.stdout)


if __name__ == "__main__":
    unittest.main()
