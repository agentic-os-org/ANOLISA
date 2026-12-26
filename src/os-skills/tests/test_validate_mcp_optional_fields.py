#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Check that validate_mcp.py rejects optional MCP fields the runtime cannot use."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "setup-mcp"
    / "scripts"
    / "validate_mcp.py"
)

# Copilot Shell reads these fields for every transport. Each value either
# throws in the runtime or turns into an unusable timeout or tool filter.
INVALID = [
    (
        "timeout string",
        {"timeout": "30s"},
        "timeout must be a number of milliseconds (got str)",
    ),
    (
        "timeout boolean",
        {"timeout": True},
        "timeout must be a number of milliseconds (got bool)",
    ),
    ("timeout zero", {"timeout": 0}, "timeout must be greater than 0"),
    ("timeout negative", {"timeout": -1}, "timeout must be greater than 0"),
    ("timeout float zero", {"timeout": 0.0}, "timeout must be greater than 0"),
    (
        "timeout over max",
        {"timeout": 2147483648},
        "timeout must not exceed 2147483647",
    ),
    (
        "timeout huge",
        {"timeout": 10**400},
        "timeout must not exceed 2147483647",
    ),
    ("trust string", {"trust": "false"}, "trust must be a boolean (got str)"),
    ("trust integer", {"trust": 1}, "trust must be a boolean (got int)"),
    ("trust list", {"trust": []}, "trust must be a boolean (got list)"),
    (
        "includeTools string",
        {"includeTools": "read_file"},
        "includeTools must be an array of strings (got str)",
    ),
    (
        "includeTools object",
        {"includeTools": {}},
        "includeTools must be an array of strings (got dict)",
    ),
    (
        "includeTools entry",
        {"includeTools": ["read_file", 2]},
        "includeTools entry 2 must be a string (got int)",
    ),
    (
        "excludeTools string",
        {"excludeTools": "read_file"},
        "excludeTools must be an array of strings (got str)",
    ),
    (
        "excludeTools object",
        {"excludeTools": {}},
        "excludeTools must be an array of strings (got dict)",
    ),
    (
        "excludeTools entry",
        {"excludeTools": [None]},
        "excludeTools entry 1 must be a string (got NoneType)",
    ),
]

VALID = [
    ("timeout integer", {"timeout": 30000}),
    ("timeout float", {"timeout": 1.5}),
    ("timeout max", {"timeout": 2147483647}),
    ("timeout null", {"timeout": None}),
    ("trust true", {"trust": True}),
    ("trust false", {"trust": False}),
    ("trust null", {"trust": None}),
    ("includeTools list", {"includeTools": ["read_file", "write_file"]}),
    ("includeTools empty", {"includeTools": []}),
    ("includeTools null", {"includeTools": None}),
    ("excludeTools list", {"excludeTools": ["shell(ls)"]}),
    ("excludeTools null", {"excludeTools": None}),
]

TRANSPORTS = [
    ("stdio", {"command": "node", "args": ["server.js"]}),
    ("http", {"httpUrl": "https://example.com/mcp"}),
    ("sse", {"url": "https://example.com/sse"}),
]


def _tree(root: Path) -> dict:
    return {
        str(path.relative_to(root)): path.read_bytes() if path.is_file() else None
        for path in sorted(root.rglob("*"))
    }


class OptionalFieldValidationTests(unittest.TestCase):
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

    def test_merge_rejects_bad_optional_fields_and_writes_nothing(self) -> None:
        original = b'{"theme":"day","mcpServers":{"old":{"command":"working"}}}\n'
        for transport, base in TRANSPORTS:
            for label, fields, message in INVALID:
                with self.subTest(transport=transport, label=label), \
                        tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    (root / "settings.json").write_bytes(original)
                    before = _tree(root)
                    batch = {"mcpServers": {
                        "good": {**base, "timeout": 30000},
                        "bad": {**base, **fields},
                    }}
                    result = self.run_cli(
                        json.dumps(batch), "--merge", str(root / "settings.json")
                    )
                    self.assertEqual(result.returncode, 1)
                    self.assertEqual(result.stdout, "")
                    self.assertIn(f"ERROR: [bad] {message}", result.stderr)
                    self.assertNotIn("[good]", result.stderr)
                    self.assertEqual(_tree(root), before)

    def test_check_rejects_bad_optional_fields_and_names_only_bad_server(self) -> None:
        for transport, base in TRANSPORTS:
            for label, fields, message in INVALID:
                with self.subTest(transport=transport, label=label), \
                        tempfile.TemporaryDirectory() as directory:
                    path = Path(directory) / "settings.json"
                    config = {"mcpServers": {
                        "good": {**base, "trust": False},
                        "bad": {**base, **fields},
                    }}
                    text = json.dumps(config)
                    path.write_text(text, encoding="utf-8")
                    result = self.run_cli("--check", str(path))
                    self.assertEqual(result.returncode, 1)
                    self.assertNotIn("OK:", result.stdout)
                    self.assertIn(f"ERROR: [bad] {message}", result.stderr)
                    self.assertEqual(result.stderr.count("ERROR:"), 1)
                    self.assertEqual(path.read_text(encoding="utf-8"), text)

    def test_valid_optional_fields_merge_and_check_unchanged(self) -> None:
        for transport, base in TRANSPORTS:
            for label, fields in VALID:
                with self.subTest(transport=transport, label=label), \
                        tempfile.TemporaryDirectory() as directory:
                    path = Path(directory) / "settings.json"
                    path.write_text('{"theme":"day"}', encoding="utf-8")
                    server = {**base, **fields}
                    result = self.run_cli(
                        json.dumps({"mcpServers": {"demo": server}}),
                        "--merge",
                        str(path),
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    saved = json.loads(path.read_text(encoding="utf-8"))
                    self.assertEqual(saved["mcpServers"]["demo"], server)
                    self.assertEqual(saved["theme"], "day")
                    check = self.run_cli("--check", str(path))
                    self.assertEqual(check.returncode, 0, check.stderr)
                    self.assertIn("OK: 1 server(s)", check.stdout)

    def test_merge_rejects_bad_optional_field_before_creating_backup(self) -> None:
        malformed = b'{"mcpServers": {"old": {"command": "working"}}\n'
        for label, fields, message in INVALID:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                path = root / "settings.json"
                path.write_bytes(malformed)
                before = _tree(root)
                batch = {"mcpServers": {"bad": {"command": "node", **fields}}}
                result = self.run_cli(json.dumps(batch), "--merge", str(path))
                self.assertEqual(result.returncode, 1)
                self.assertIn(f"ERROR: [bad] {message}", result.stderr)
                self.assertNotIn("WARNING: Could not parse", result.stderr)
                self.assertEqual(_tree(root), before)
                self.assertFalse((root / "settings.json.bak").exists())

    def test_diagnostics_do_not_echo_optional_field_values(self) -> None:
        secret = "sk-optional-secret-value"
        cases = [
            {"timeout": secret},
            {"trust": secret},
            {"includeTools": secret},
            {"excludeTools": [secret, 7]},
        ]
        for fields in cases:
            with self.subTest(fields=fields), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "settings.json"
                path.write_text(
                    json.dumps({"mcpServers": {"bad": {"command": "node", **fields}}}),
                    encoding="utf-8",
                )
                result = self.run_cli("--check", str(path))
                self.assertEqual(result.returncode, 1)
                self.assertNotIn(secret, result.stderr)
                self.assertNotIn(secret, result.stdout)

    def test_timeout_boundaries(self) -> None:
        cases = (
            (1, True),
            (1.5, True),
            (2147483647, True),
            (2147483647.0, True),
            (0, False),
            (0.0, False),
            (-0.5, False),
            (2147483648, False),
            (2147483647.5, False),
            (10**400, False),
        )
        for value, accepted in cases:
            with self.subTest(value=value), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "settings.json"
                path.write_text(
                    json.dumps(
                        {"mcpServers": {"s": {"command": "node", "timeout": value}}}
                    ),
                    encoding="utf-8",
                )
                result = self.run_cli("--check", str(path))
                self.assertEqual(result.returncode, 0 if accepted else 1, result.stderr)

    def test_null_optional_fields_behave_like_omitted(self) -> None:
        for transport, base in TRANSPORTS:
            with self.subTest(transport=transport), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "settings.json"
                server = {
                    **base,
                    "timeout": None,
                    "trust": None,
                    "includeTools": None,
                    "excludeTools": None,
                }
                result = self.run_cli(
                    json.dumps({"mcpServers": {"demo": server}}), "--merge", str(path)
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                check = self.run_cli("--check", str(path))
                self.assertEqual(check.returncode, 0, check.stderr)


if __name__ == "__main__":
    unittest.main()
