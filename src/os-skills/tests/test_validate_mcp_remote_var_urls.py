#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for remote MCP URLs starting with $VAR or ${VAR}."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai" / "setup-mcp" / "scripts" / "validate_mcp.py"
)


def load_module():
    spec = importlib.util.spec_from_file_location(
        "validate_mcp_remote_var_urls", SCRIPT
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


INVALID_VAR_URLS = (
    "$MCP_URL not a url",
    "${MCP_URL} trailing",
    "${MCP_URL} extra garbage",
    "$MCP_URL\\bad",
    "$MCP_URL\u00a0trailing",
    "$MCP_ORIGIN:badport/mcp",
    "$MCP_ORIGIN:65536/mcp",
    "$MCP_ORIGIN:70000/mcp",
    "$MCP_ORIGIN:99999/mcp",
    "$MCP_ORIGIN:-1/mcp",
    "$MCP_ORIGIN:8080:9090/mcp",
    "$MCP_ORIGIN:$PORT:$EXTRA/mcp",
    "$MCP_ORIGIN:0x10/mcp",
    "$MCP_ORIGIN:${PORT}extra/mcp",
    "$MCP_ORIGIN:\u0668\u0660/mcp",
    "$MCP_ORIGIN:$\u0660/mcp",
    "$MCP_ORIGIN:$PORT\u00e9/mcp",
    "$PROTO://",
    "$PROTO:///path",
    "$PROTO://bad host/mcp",
    "$PROTO://host^bad/mcp",
    "$PROTO://host:70000/mcp",
    "$PROTO://[::1/mcp",
    "$PROTO://[::1%eth0]:8080/mcp",
    "${BAD",
    "${}",
    "$",
    "$MCP_URL\textra",
    "$MCP_URL\n",
)

INVALID_IPV4_VAR_URLS = (
    "$PROTO://127.0.0.999/mcp",
    "${SCHEME}://999.1.1.1:8080/mcp",
)

VALID_VAR_URLS = (
    "$MCP_URL",
    "${MCP_URL}",
    " $MCP_URL ",
    "$MCP_URL/sse",
    "${MCP_URL}/v1/mcp?key=$API_KEY",
    "${BASE_URL}/mcp?token=$TOKEN#frag",
    "$BASE_URL?token=$TOKEN",
    "$BASE_URL#frag",
    "$MCP_URL/mcp?q=1%202",
    "$PROTO://example.com/mcp",
    "${SCHEME}://${HOST}:${PORT}/mcp",
    "$PROTO://[${IPV6_HOST}]:${PORT}/mcp",
    "$PROTO://127.0.0.$OCTET/mcp",
    "${BASE_URL}${MCP_PATH}",
    "${SUBDOMAIN}.example.com/mcp",
    "${ORIGIN}-staging/mcp",
    "$MCP_ORIGIN:0/mcp",
    "$MCP_ORIGIN:8080/mcp",
    "$MCP_ORIGIN:65535/mcp",
    "$MCP_ORIGIN:$PORT/mcp",
    "$MCP_ORIGIN:80$PORT/mcp",
    "$MCP_ORIGIN:/mcp",
    "${MCP_ORIGIN}:${PORT}",
    "https://$HOST:$PORT/mcp",
    "http://[${IPV6_HOST}]:${PORT}/mcp",
)


class RemoteVarUrlValidationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = load_module()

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

    def run_check(self, servers: dict) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            path.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")
            return self.run_cli("--check", str(path))

    def test_unit_rejects_malformed_leading_var_urls(self) -> None:
        for address in INVALID_VAR_URLS:
            with self.subTest(address=address):
                self.assertFalse(self.module._valid_remote_address(address))

    def test_unit_rejects_invalid_ipv4_host_after_scheme_var(self) -> None:
        for address in INVALID_IPV4_VAR_URLS:
            with self.subTest(address=address):
                self.assertTrue(self.module._valid_remote_address(address))
                self.assertTrue(self.module._has_invalid_ipv4_host(address))

    def test_unit_accepts_valid_var_urls(self) -> None:
        for address in VALID_VAR_URLS:
            with self.subTest(address=address):
                self.assertTrue(self.module._valid_remote_address(address))
                self.assertFalse(self.module._has_invalid_ipv4_host(address))

    def test_cli_check_and_merge_reject_malformed_var_urls(self) -> None:
        for field in ("httpUrl", "url"):
            for address in (
                "$MCP_URL not a url",
                "${MCP_URL} trailing",
                "$MCP_URL\\bad",
                "$MCP_ORIGIN:badport/mcp",
                "$MCP_ORIGIN:70000/mcp",
                "$MCP_ORIGIN:$\u0660/mcp",
                "$MCP_ORIGIN:$PORT\u00e9/mcp",
                "$PROTO://",
                "$PROTO://host:70000/mcp",
                "${BAD",
                "${}",
            ):
                servers = {"good": {"command": "node"}, "demo": {field: address}}
                with self.subTest(
                    field=field, address=address
                ), tempfile.TemporaryDirectory() as directory:
                    check = self.run_check(servers)
                    self.assertEqual(check.returncode, 1, check.stdout)
                    self.assertIn(
                        f"ERROR: [demo] {field} must be an absolute HTTP(S) URL",
                        check.stderr,
                    )
                    self.assertNotIn(address, check.stderr)
                    self.assertNotIn("[good]", check.stderr)
                    self.assertNotIn("OK:", check.stdout)

                    path = Path(directory) / "settings.json"
                    backup = Path(directory) / "settings.json.bak"
                    original = b'{"mcpServers":{"demo":{"command":"working"}}}\n'
                    path.write_bytes(original)
                    backup.write_bytes(b"older backup")
                    merge = self.run_cli(
                        json.dumps({"mcpServers": servers}), "--merge", str(path)
                    )
                    self.assertEqual(merge.returncode, 1, merge.stdout)
                    self.assertEqual(merge.stderr, check.stderr)
                    self.assertEqual(merge.stdout, "")
                    self.assertEqual(path.read_bytes(), original)
                    self.assertEqual(backup.read_bytes(), b"older backup")
                    self.assertEqual(set(path.parent.iterdir()), {path, backup})

    def test_cli_check_and_merge_reject_invalid_ipv4_after_scheme_var(self) -> None:
        for field in ("httpUrl", "url"):
            for address in INVALID_IPV4_VAR_URLS:
                servers = {"good": {"command": "node"}, "demo": {field: address}}
                with self.subTest(
                    field=field, address=address
                ), tempfile.TemporaryDirectory() as directory:
                    check = self.run_check(servers)
                    self.assertEqual(check.returncode, 1, check.stdout)
                    self.assertIn(
                        f"ERROR: [demo] {field} has an invalid IPv4 address",
                        check.stderr,
                    )
                    path = Path(directory) / "settings.json"
                    merge = self.run_cli(
                        json.dumps({"mcpServers": servers}), "--merge", str(path)
                    )
                    self.assertEqual(merge.returncode, 1, merge.stdout)
                    self.assertEqual(merge.stderr, check.stderr)
                    self.assertFalse(path.exists())

    def test_cli_merge_and_check_round_trip_valid_var_urls(self) -> None:
        servers = {
            f"{field}-{index}": {field: address}
            for field in ("httpUrl", "url")
            for index, address in enumerate(VALID_VAR_URLS)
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
            self.assertIn(f"OK: {len(servers)} server(s)", check.stdout)


if __name__ == "__main__":
    unittest.main()
