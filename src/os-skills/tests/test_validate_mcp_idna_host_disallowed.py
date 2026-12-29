#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for IDNA-disallowed host characters in MCP URLs."""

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


class IdnaDisallowedHostCharacterTests(unittest.TestCase):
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

    def test_idna_disallowed_host_chars_fail_check_and_merge(self) -> None:
        bad_addresses = (
            "http://exa\u200emple.com/mcp",
            "http://exa\u200fmple.com/mcp",
            "http://exa\u202emple.com/mcp",
            "http://exa\u202amle.com/mcp",
            "http://exa\u2066mple.com/mcp",
            "http://exa\u061cmple.com/mcp",
            "http://exa\u0600mple.com/mcp",
            "http://exa\u180emple.com/mcp",
            "http://exa\u009fmple.com/mcp",
            "http://exa\u0085mple.com/mcp",
            "http://exa\u1680mple.com/mcp",
            "http://exa\u2028mple.com/mcp",
            "http://exa\u2029mple.com/mcp",
            "http://exa\ue000mple.com/mcp",
            "http://exa\u2024mple.com/mcp",
            "http://exa\u2025mple.com/mcp",
            "http://exa\u2026mple.com/mcp",
            "http://exa\ufe12mple.com/mcp",
            "http://exa\ufe19mple.com/mcp",
            "http://exa\ufe30mple.com/mcp",
            "http://exa\ufe52mple.com/mcp",
            "http://exa\u200emple.com:8080/mcp",
            "http://exa%E2%80%8Emple.com/mcp",
            "http://exa%E2%80%AEample.com/mcp",
            "http://exa%C2%9Fmple.com/mcp",
            "http://exa%E1%9A%80mple.com/mcp",
            "http://exa%E2%80%A8mple.com/mcp",
            "http://exa%E2%80%A4mple.com/mcp",
            "http://exa%EF%B9%92mple.com/mcp",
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

    def test_idna_ignored_and_contextual_hosts_still_round_trip(self) -> None:
        addresses = (
            "http://exa\u00admple.com/mcp",
            "http://exa\u200bmple.com/mcp",
            "http://exa\u2060mple.com/mcp",
            "http://exa\u2064mple.com/mcp",
            "http://exa\ufeffmple.com/mcp",
            "http://exa\U0001bca0mple.com/mcp",
            "http://\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645.com/mcp",
            "http://\u0d15\u0d4d\u200d.com/mcp",
            "http://\u4f8b\u3048.jp/mcp",
            "http://ex\u00e4mple.com/mcp",
            "http://exa\U0001f600mple.com/mcp",
            "http://example\u3002com/mcp",
            "http://\uff11\uff12\uff17.\uff10.\uff10.\uff11/mcp",
            "http://%e4%be%8b%e3%81%88.jp/mcp",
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

    def test_valid_remote_host_rejects_idna_disallowed_chars(self) -> None:
        spec = importlib.util.spec_from_file_location("validate_mcp_idna_disallowed", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        for bad in (
            "exa\u200emple.com",
            "exa\u200fmple.com",
            "exa\u202emple.com",
            "exa\u2066mple.com",
            "exa\u009fmple.com",
            "exa\u1680mple.com",
            "exa\ue000mple.com",
            "exa\u2024mple.com",
            "exa\u2026mple.com",
            "exa\ufe52mple.com",
        ):
            parts = SimpleNamespace(netloc=bad, hostname=bad)
            self.assertFalse(module._valid_remote_host(parts), bad)
        for good in (
            "example.com",
            "exa\u00admple.com",
            "exa\u200bmple.com",
            "exa\u200cmple.com",
            "exa\u200dmple.com",
            "exa\u2060mple.com",
            "exa\ufeffmple.com",
            "exa\u3002mple.com",
            "exa\U0001f600mple.com",
            "exa\u00e4mple.com",
            "xn--bcher-kva.example",
            "XN--BCHER-KVA.example",
            "xn--strae-oqa.de",
            "xn--ls8h.com",
            "xn--fiqs8s",
        ):
            parts = SimpleNamespace(netloc=good, hostname=good)
            self.assertTrue(module._valid_remote_host(parts), good)

    def test_idna_empty_and_malformed_punycode_hosts_are_rejected(self) -> None:
        bad_addresses = (
            "https://\u200b/mcp",
            "https://\ufeff:8080/mcp",
            "https://\u00ad/mcp",
            "https://%e2%80%8b/mcp",
            "https://xn--/mcp",
            "https://xn--a/mcp",
            "https://xn--ascii-only/mcp",
            "https://xn--example.com/mcp",
            "https://sub.xn--9999999999999999.example.com/mcp",
            "https://x\u200bn--a/mcp",
            "https://\uff58\uff4e--a/mcp",
            "https://xn--a-qgn.example/mcp",
            "https://xn--a-ecp.example/mcp",
            "https://xn--mi7ccd.example/mcp",
            "https://xn--ab-irw.example/mcp",
        )
        for address in bad_addresses:
            with self.subTest(
                address=address
            ), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "settings.json"
                path.write_text(
                    json.dumps({"mcpServers": {"demo": {"httpUrl": address}}}),
                    encoding="utf-8",
                )
                check = self.run_cli("--check", str(path))
                self.assertEqual(check.returncode, 1, check.stdout)
                self.assertIn(
                    "ERROR: [demo] httpUrl must be an absolute HTTP(S) URL",
                    check.stderr,
                )
                self.assertNotIn("Traceback", check.stderr)

    def test_idna_ignored_chars_around_ipv4_match_whatwg_url_parsing(self) -> None:
        bad_ipv4 = (
            "https://256.0.0.1\u200b/mcp",
            "https://192.168.1.300\ufeff/mcp",
            "https://192.168.1.300\u00ad/mcp",
            "https://256.0.0.1%e2%80%8b/mcp",
        )
        for address in bad_ipv4:
            with self.subTest(
                bad_ipv4=address
            ), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "settings.json"
                path.write_text(
                    json.dumps({"mcpServers": {"demo": {"httpUrl": address}}}),
                    encoding="utf-8",
                )
                check = self.run_cli("--check", str(path))
                self.assertEqual(check.returncode, 1, check.stdout)
                self.assertIn("invalid IPv4 address", check.stderr)

        good_addresses = (
            "https://\u200b127.0.0.1/mcp",
            "https://127.\u200b0.0.1/mcp",
            "https://127.0.0.\ufeff1/mcp",
            "https://xn--bcher-kva.example/mcp",
            "https://XN--BCHER-KVA.example/mcp",
            "https://xn--strae-oqa.de/mcp",
            "https://xn--ls8h.com/mcp",
            "https://xn--fiqs8s/mcp",
        )
        servers = {
            f"ok-{idx}": {"httpUrl": addr} for idx, addr in enumerate(good_addresses)
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            path.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")
            check = self.run_cli("--check", str(path))
            self.assertEqual(check.returncode, 0, check.stderr)


if __name__ == "__main__":
    unittest.main()
