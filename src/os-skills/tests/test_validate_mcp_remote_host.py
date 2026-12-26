#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for forbidden host characters and IPv6 zones in MCP URLs."""

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai" / "setup-mcp" / "scripts" / "validate_mcp.py"
)


class RemoteHostValidationTests(unittest.TestCase):
    @staticmethod
    def run_cli(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env={**os.environ, "PYTHONUTF8": "1"},
            check=False,
        )

    def test_forbidden_hosts_and_ipv6_zones_fail_check_and_merge(self) -> None:
        bad_addresses = (
            "https://<your-mcp-host>/private",
            "https://<server>:8080/private",
            "https://mcp.example.com|backup/private",
            "https://mcp^example.com/private",
            "http://example%20host/private",
            "http://example%3chost/private",
            "http://example%25com/private",
            "http://example%zzhost/private",
            "http://example%ff.com/private",
            "\u00a0https://example.com/private",
            "http://example.com\u00a0",
            "http://example.com:8080\u3000",
            "http://example.com%C2%A0/private",
            "http://example.com%E3%80%80/private",
            "http://[fe80::1%25eth0]:8080/private",
            "http://[::1%eth0]:8080/private",
            "http://[fe80::${LAST}%25eth0]:8080/private",
            "http://[::1]x/private",
            "http://[::1]]/private",
            "http://[::1]:+80/private",
        )
        for address in bad_addresses:
            for field in ("httpUrl", "url"):
                servers = {"good": {"command": "node"}, "demo": {field: address}}
                with self.subTest(
                    address=address, field=field
                ), tempfile.TemporaryDirectory() as directory:
                    path = Path(directory) / "settings.json"
                    path.write_text(
                        json.dumps({"mcpServers": servers}), encoding="utf-8"
                    )
                    check = self.run_cli("--check", str(path))
                    self.assertEqual(check.returncode, 1, check.stdout)
                    self.assertIn(
                        f"ERROR: [demo] {field} must be an absolute HTTP(S) URL",
                        check.stderr,
                    )
                    self.assertNotIn("private", check.stderr)
                    self.assertNotIn("Traceback", check.stderr)

                    original = b'{"mcpServers":{"demo":{"command":"working"}}}\n'
                    backup = Path(directory) / "settings.json.bak"
                    path.write_bytes(original)
                    backup.write_bytes(b"older backup")
                    merge = self.run_cli(
                        json.dumps({"mcpServers": servers}), "--merge", str(path)
                    )
                    self.assertEqual(merge.returncode, 1)
                    self.assertEqual(merge.stderr, check.stderr)
                    self.assertEqual(merge.stdout, "")
                    self.assertEqual(path.read_bytes(), original)
                    self.assertEqual(backup.read_bytes(), b"older backup")
                    self.assertEqual(set(path.parent.iterdir()), {path, backup})

    def test_valid_hosts_and_non_host_delimiters_still_round_trip(self) -> None:
        addresses = (
            "https://example.com/<path>?a=<foo>&b=c|d",
            "http://user:p|s^s@example.com/mcp",
            "http://example%2ecom/mcp",
            "http://%e4%be%8b%e3%81%88.jp/mcp",
            "http://[::1]/mcp",
            "http://[::1]:/mcp",
            "https://[::1]:443/mcp",
            "http://[::1]:3000/mcp",
            "http://[::ffff:192.168.1.10]:8080/mcp",
            "http://[fe80::${LAST}]:8080/mcp",
            "http://[${IPV6}]:${PORT}/mcp",
        )
        servers = {
            f"{field}-{idx}": {field: addr}
            for field in ("httpUrl", "url")
            for idx, addr in enumerate(addresses)
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            merge = self.run_cli(
                json.dumps({"mcpServers": servers}), "--merge", str(path)
            )
            self.assertEqual(merge.returncode, 0, merge.stderr)
            self.assertEqual(
                json.loads(path.read_text(encoding="utf-8"))["mcpServers"], servers
            )
            check = self.run_cli("--check", str(path))
            self.assertEqual(check.returncode, 0, check.stderr)

    def test_valid_remote_host_parses_bracketed_hostport_directly(self) -> None:
        spec = importlib.util.spec_from_file_location("validate_mcp_host", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        for bad in ("[::1]x", "[::1]]", "[::1]:+80", "[::1]:65536"):
            parts = SimpleNamespace(netloc=bad, hostname="::1")
            self.assertFalse(module._valid_remote_host(parts), bad)
        for good in ("[::1]", "[::1]:", "[::1]:443"):
            parts = SimpleNamespace(netloc=good, hostname="::1")
            self.assertTrue(module._valid_remote_host(parts), good)


if __name__ == "__main__":
    unittest.main()
