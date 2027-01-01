#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for IDNA-mapped forbidden host characters in MCP URLs."""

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


class IdnaHostCharacterTests(unittest.TestCase):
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

    def test_fullwidth_host_delimiters_fail_check_and_merge(self) -> None:
        bad_addresses = (
            "http://exa\uff3bmple.com/mcp",
            "http://exa\uff3cmple.com/mcp",
            "http://exa\uff3dmple.com/mcp",
            "http://exa\uff3emple.com/mcp",
            "http://exa\uff5cmple.com/mcp",
            "http://exa\uff1cmple.com/mcp",
            "http://exa\uff1emple.com/mcp",
            "http://exa\uff05mple.com/mcp",
            "http://exa\uff3bmple.com:8080/mcp",
            "http://example.com\uff3b80/mcp",
            "http://example.com\uff0580/mcp",
            "http://exa%EF%BC%BBmple.com/mcp",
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

    def test_idna_mapped_hosts_that_whatwg_accepts_still_round_trip(self) -> None:
        addresses = (
            "http://\uff11\uff12\uff17.\uff10.\uff10.\uff11/mcp",
            "http://\u2460\u2461\u2462\u2463/mcp",
            "http://example\u3002com/mcp",
            "http://example\uff0ecom/mcp",
            "http://example\uff61com/mcp",
            "http://%e4%be%8b%e3%81%88.jp/mcp",
            "http://\u4f8b\u3048.jp/mcp",
            "http://ex\u00e4mple.com/mcp",
            "https://example.com/<path>?a=<foo>&b=c|d",
            "http://user:p|s^s@example.com/mcp",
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

    def test_valid_remote_host_normalizes_fullwidth_delimiters(self) -> None:
        spec = importlib.util.spec_from_file_location("validate_mcp_idna", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        for bad in (
            "exa\uff3bmple.com",
            "exa\uff3cmple.com",
            "exa\uff3dmple.com",
            "exa\uff3emple.com",
            "exa\uff5cmple.com",
            "exa\uff1cmple.com",
            "exa\uff1emple.com",
            "exa\uff05mple.com",
            "example.com\uff3b80",
        ):
            parts = SimpleNamespace(netloc=bad, hostname=bad)
            self.assertFalse(module._valid_remote_host(parts), bad)
        for good in (
            "example.com",
            "example\uff0ecom",
            "example\u3002com",
            "\uff11\uff12\uff17.\uff10.\uff10.\uff11",
        ):
            parts = SimpleNamespace(netloc=good, hostname=good)
            self.assertTrue(module._valid_remote_host(parts), good)


if __name__ == "__main__":
    unittest.main()
