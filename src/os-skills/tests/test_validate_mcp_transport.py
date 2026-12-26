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

    def run_check(self, servers):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            path.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")
            return self.run_cli("--check", str(path))

    def test_merge_rejects_the_whole_batch_with_check_diagnostics(self) -> None:
        servers = {
            "extra": {"command": "local"},
            "demo": {"command": " "},
            "remote": {"httpUrl": 42},
            "empty": {"url": None},
            "missing": {"args": []},
            "multiple": {"command": "local", "url": "https://example.com/sse"},
            "invalid": [],
        }
        expected = self.run_check(servers)
        self.assertEqual(expected.returncode, 1)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            original = b'{"theme":"day","mcpServers":{"demo":{"command":"working"}}}\n'
            path.write_bytes(original)
            result = self.run_cli(
                json.dumps({"mcpServers": servers}), "--merge", str(path)
            )
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stderr, expected.stderr)
            self.assertEqual(result.stdout, "")
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_invalid_stdio_args_reject_batch_without_echoing_values(self) -> None:
        servers = {
            "extra": {"command": "local"},
            "demo": {"command": "node", "args": ["private.js", "--port", 8080]},
        }
        check = self.run_check(servers)
        self.assertEqual(check.returncode, 1)
        self.assertEqual(check.stdout, "")
        self.assertEqual(
            check.stderr.strip(), "ERROR: [demo] args must be an array of strings"
        )

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            original = b'{"mcpServers":{"demo":{"command":"node","args":["ok.js"]}}}\n'
            path.write_bytes(original)
            backup = path.with_name("settings.json.bak")
            backup.write_bytes(b"previous")
            result = self.run_cli(
                json.dumps({"mcpServers": servers}), "--merge", str(path)
            )
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stderr, check.stderr)
            self.assertEqual(result.stdout, "")
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(backup.read_bytes(), b"previous")
            self.assertEqual(set(path.parent.iterdir()), {path, backup})

    def test_nul_in_stdio_command_or_argument_prevents_the_whole_merge(self) -> None:
        for field, config in (
            ("command", {"command": "node\x00extra"}),
            ("args", {"command": "node", "args": ["ok.js", "bad\x00arg"]}),
        ):
            with self.subTest(field=field), tempfile.TemporaryDirectory() as directory:
                servers = {"extra": {"command": "local"}, "demo": config}
                check = self.run_check(servers)
                self.assertEqual(check.returncode, 1)
                self.assertIn(f"[demo] {field}", check.stderr)
                self.assertIn("NUL", check.stderr)

                path = Path(directory) / "settings.json"
                original = b'{"mcpServers":{"demo":{"command":"working"}}}\n'
                path.write_bytes(original)
                result = self.run_cli(
                    json.dumps({"mcpServers": servers}), "--merge", str(path)
                )
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stderr, check.stderr)
                self.assertEqual(result.stdout, "")
                self.assertEqual(path.read_bytes(), original)
                self.assertEqual(list(path.parent.iterdir()), [path])

    def test_bad_remote_addresses_do_not_replace_working_servers(self) -> None:
        servers = {
            "docs": {"httpUrl": "https://example.com:bad/mcp?token=$KEY"},
            "events": {"url": "/sse"},
            "missing": {"url": "https:///sse"},
            "invalid": {"httpUrl": "http://[::1/mcp"},
            "port": {"url": "http://localhost:65536/"},
            "scheme": {"httpUrl": "ftp://example.com/data"},
            "space": {"url": "https://example .com/sse"},
            "control": {"httpUrl": "https://example.com/\npath"},
            "bad_var_port": {"httpUrl": "http://$HOST:bad/mcp"},
            "invalid_var": {"url": "$"},
        }
        check = self.run_check(servers)
        self.assertEqual(check.returncode, 1, check.stdout)
        for name, config in servers.items():
            (field,) = config
            self.assertIn(f"ERROR: [{name}] {field}", check.stderr)
            self.assertNotIn(config[field], check.stderr)
        self.assertNotIn("Traceback", check.stderr)

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            original = b'{"mcpServers":{"docs":{"httpUrl":"https://example.com"}}}\n'
            path.write_bytes(original)
            servers["extra"] = {"command": "node"}
            result = self.run_cli(
                json.dumps({"mcpServers": servers}), "--merge", str(path)
            )
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stderr, check.stderr)
            self.assertEqual(result.stdout, "")
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_remote_addresses_and_runtime_templates_round_trip(self) -> None:
        servers = {
            "local": {"url": "http://localhost:8080/sse"},
            "ipv6": {"httpUrl": "http://[::1]:3000/mcp"},
            "remote": {"httpUrl": "HTTPS://example.com/path?q=1%202"},
            "base": {"url": "$BASE_URL/sse"},
            "braced": {"url": "${EVENTS_URL}"},
            "bind": {"httpUrl": "http://[${IPV6}]:${PORT}/mcp"},
            "template": {"httpUrl": "https://${HOST}:$PORT/mcp"},
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            result = self.run_cli(
                json.dumps({"mcpServers": servers}), "--merge", str(path)
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                json.loads(path.read_text(encoding="utf-8"))["mcpServers"], servers
            )
            check = self.run_cli("--check", str(path))
            self.assertEqual(check.returncode, 0, check.stderr)

    def test_empty_arguments_and_literal_backslashes_are_valid(self) -> None:
        result = self.run_check({"demo": {"command": "node", "args": ["", r"\u0000"]}})
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_invalid_merge_precedes_directory_creation_and_backup(self) -> None:
        payload = '{"mcpServers":{"demo":{"url":""}}}'
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "nested" / "settings.json"
            result = self.run_cli(payload, "--merge", str(path))
            self.assertEqual(result.returncode, 1)
            self.assertFalse(path.parent.exists())

            path.parent.mkdir()
            path.write_bytes(b"{")
            backup = path.with_suffix(".json.bak")
            backup.write_bytes(b"previous")
            result = self.run_cli(payload, "--merge", str(path))
            self.assertEqual(result.returncode, 1)
            self.assertIn("ERROR: [demo] url", result.stderr)
            self.assertNotIn("WARNING:", result.stderr)
            self.assertEqual(path.read_bytes(), b"{")
            self.assertEqual(backup.read_bytes(), b"previous")

    def test_merge_only_checks_incoming_servers(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            path.write_text(
                '{"theme":"day","mcpServers":{"legacy":{},"demo":{"command":null}}}',
                encoding="utf-8",
            )
            servers = {
                "demo": {"command": "local"},
                "remote": {"httpUrl": "https://example.com/mcp"},
                "events": {"url": "https://example.com/sse"},
            }
            result = self.run_cli(
                json.dumps({"mcpServers": servers}), "--merge", str(path)
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                json.loads(path.read_text(encoding="utf-8")),
                {"theme": "day", "mcpServers": {"legacy": {}, **servers}},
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

    def test_invalid_ipv4_hosts_do_not_replace_working_servers(self) -> None:
        for address in (
            "http://192.168.1.10.8080/private",
            "http://192.168.1.300:8080/private",
            "http://192.168.1.%33%30%30/private",
            "https://%30%58%31%30%30.1/private",
            "http://127%2e0%2e65536/private",
            "http://localhost.8080/private",
            "https://user:private@127.0.0.999/",
            "http://$USER:private@192.168.1.300:$PORT/",
            "http://192..168.1/private",
            "http://192.168.1.08/private",
            "http://0x100.0.0.1/private",
            "http://1.2.3.4.5./private",
            "http://127.0.65536/private",
            "http://4294967296/private",
            "http://" + "9" * 5000 + "/private",
            "http://１２７.０.０.２５６/private",
            "http://127.0.0.２５６/private",
            "http://１.２.３.４.５/private",
            "http://０x１００００００００/private",
            "http://𝟏𝟐𝟕.𝟎.𝟎.𝟐𝟓𝟔/private",
            "http://¹²⁷.⁰.⁰.²⁵⁶/private",
            "http://₁₂₇.₀.₀.₂₅₆/private",
            "http://127.0.0.256。/private",
            "http://.１２７.０.０.２５６/private",
            "http://127..０.２５６/private",
            "http://" + "１" * 64 + "/private",
        ):
            for field in ("httpUrl", "url"):
                servers = {"good": {"command": "node"}, "demo": {field: address}}
                with self.subTest(
                    address=address[:50], field=field
                ), tempfile.TemporaryDirectory() as directory:
                    check = self.run_check(servers)
                    self.assertEqual(check.returncode, 1, check.stdout)
                    self.assertIn(
                        f"ERROR: [demo] {field} has an invalid IPv4 address",
                        check.stderr,
                    )
                    self.assertEqual(len(check.stderr.splitlines()), 1)
                    self.assertNotIn("private", check.stderr)

                    # The bad entry also keeps the good one from being merged.
                    path = Path(directory) / "settings.json"
                    backup = Path(directory) / "settings.json.bak"
                    original = b'{"mcpServers":{"demo":{"command":"working"}}}\n'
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

    def test_usable_and_undecided_hosts_round_trip(self) -> None:
        addresses = (
            "http://192.168.1.10:8080/mcp",
            "http://255.255.255.255./mcp",
            # Short, octal and hexadecimal forms that URL parsers accept.
            "http://127.1/mcp",
            "http://127%2e0%2e0%2e1/mcp",
            "http://%30%58%37f.1/mcp",
            "https://%65xample.com/mcp",
            "http://127.0.65535/mcp",
            "http://2130706433/mcp",
            "http://0177.0.0.0x1/mcp",
            "http://[::ffff:192.168.1.10]:8080/mcp",
            # Names with digits, and numbers outside the host.
            "https://example.com/v1.300?ip=1.2.3.400",
            "https://1.300@example.com/mcp",
            "https://10.example.com/mcp",
            "https://mcp-300.internal:8080/mcp",
            "https://1.2.3.4.5.nip.io/mcp",
            "https://server.v2/mcp",
            # The real host is known only at runtime, or needs IDNA mapping.
            "http://192.168.1.$LAST:8080/mcp",
            "http://$SUBNET.300/mcp",
            "http://192.168.1.300$SUFFIX/mcp",
            "http://[fe80::${LAST}]:8080/mcp",
            "http://192\u3002168.300/mcp",
            "http://１２７.０.０.１/mcp",
            "http://１２７.１/mcp",
            "http://①②③④/mcp",
            "http://example。com/mcp",
            "http://１２７.０.０.１。/mcp",
            "http://" + "１" * 64 + ".com/mcp",
        )
        servers = {
            f"{field}-{index}": {field: address}
            for field in ("httpUrl", "url")
            for index, address in enumerate(addresses)
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            result = self.run_cli(
                json.dumps({"mcpServers": servers}), "--merge", str(path)
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                json.loads(path.read_text(encoding="utf-8"))["mcpServers"], servers
            )
            check = self.run_cli("--check", str(path))
            self.assertEqual(check.returncode, 0, check.stderr)


if __name__ == "__main__":
    unittest.main()
