#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for env and headers JSON-object validation in validate_mcp.py."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "ai" / "setup-mcp" / "scripts" / "validate_mcp.py"


def _run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True)


class TestEnvAndHeadersShape(unittest.TestCase):
    def test_merge_and_check_reject_non_object_env_and_headers(self):
        bad_payloads = [
            {"mcpServers": {"s": {"command": "npx", "env": ["FOO=bar"]}}},
            {"mcpServers": {"s": {"command": "npx", "env": "FOO=bar"}}},
            {"mcpServers": {"s": {"httpUrl": "https://example.com/mcp", "headers": ["Auth: x"]}}},
            {"mcpServers": {"s": {"url": "https://example.com/sse", "headers": None}}},
        ]
        for payload in bad_payloads:
            with self.subTest(payload=payload):
                with tempfile.TemporaryDirectory() as tmp:
                    target = Path(tmp) / "settings.json"
                    res_m = _run(json.dumps(payload), "--merge", str(target))
                    self.assertEqual(res_m.returncode, 1, res_m.stdout + res_m.stderr)
                    self.assertIn("ERROR:", res_m.stderr)
                    self.assertFalse(target.exists())

                    target.write_text(json.dumps(payload), encoding="utf-8")
                    res_c = _run("--check", str(target))
                    self.assertEqual(res_c.returncode, 1, res_c.stdout + res_c.stderr)
                    self.assertIn("ERROR:", res_c.stderr)

    def test_valid_object_env_and_headers_compatibility(self):
        payload = {
            "mcpServers": {
                "local": {"command": "npx", "env": {"DEBUG": "true"}},
                "remote": {"httpUrl": "https://example.com/mcp", "headers": {"Authorization": "Bearer $TOK"}},
            }
        }
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "settings.json"
            self.assertEqual(_run(json.dumps(payload), "--merge", str(target)).returncode, 0)
            self.assertEqual(_run("--check", str(target)).returncode, 0)

    def test_absent_env_and_headers_counterexample(self):
        payload = {"mcpServers": {"bare": {"command": "npx"}}}
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "settings.json"
            self.assertEqual(_run(json.dumps(payload), "--merge", str(target)).returncode, 0)
            self.assertEqual(_run("--check", str(target)).returncode, 0)


if __name__ == "__main__":
    unittest.main()
