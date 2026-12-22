#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Check that validate_mcp.py rejects remote headers an HTTP client cannot send."""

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

NAME = "has an invalid name"
VALUE = "has an invalid value"

# Node's fetch(), which Copilot Shell uses, throws for each of these.
INVALID = [
    ("space in name", "Content Type", "ok", NAME),
    ("colon after name", "X-Example:", "ok", NAME),
    ("whole line as name", "Authorization: Bearer private-token", "", NAME),
    ("empty name", "", "ok", NAME),
    ("leading space in name", " X-Example", "ok", NAME),
    ("line feed after name", "X-Example\n", "ok", NAME),
    ("non-ASCII name", "X-令牌", "ok", NAME),
    ("variable as name", "${HEADER_NAME}", "ok", NAME),
    ("line feed in value", "X-Example", "private-a\nb", VALUE),
    ("carriage return in value", "X-Example", "private-a\rb", VALUE),
    ("injected header", "X-Example", "private-a\r\nX-Other: b", VALUE),
    ("folded value", "X-Example", "private-a\n b", VALUE),
    ("line feed before variable", "X-Example", "private-a\n$TOKEN", VALUE),
    ("line feed after variable", "X-Example", "${TOKEN}\nprivate-a", VALUE),
    ("line feed inside braces", "X-Example", "${private\na}", VALUE),
    ("control character", "X-Example", "private-\x1ba", VALUE),
    ("vertical tab at the end", "X-Example", "private-a\x0b", VALUE),
    ("DEL", "X-Example", "private-a\x7fb", VALUE),
    ("non-Latin-1 value", "Authorization", "Bearer private-令牌", VALUE),
    ("curly quotes", "X-Example", "“private-a”", VALUE),
    ("non-ASCII unbraced variable", "X-Example", "$令牌", VALUE),
    ("list value", "X-Example", ["private-a\r\nX-Other: b"], VALUE),
    ("dict value", "X-Example", {"token": "private-a"}, VALUE),
    ("int value", "X-Example", 12345, VALUE),
    ("bool value", "X-Example", True, VALUE),
    ("null value", "X-Example", None, VALUE),
]

# fetch() sends each of these. It trims whitespace and line breaks at the ends.
VALID = [
    ("bearer variable", "Authorization", "Bearer $MY_API_TOKEN"),
    ("braced variable", "Authorization", "Bearer ${MY_API_TOKEN}"),
    ("non-ASCII braced variable", "Authorization", "Bearer ${令牌}"),
    ("every name symbol", "!#$%&'*+-.^_`|~09azAZ", "ok"),
    ("punctuation in value", "Accept", 'text/html; q="0.9", */*:=\\{}'),
    ("inner tab", "X-Example", "a\tb"),
    ("empty value", "X-Example", ""),
    ("spaces only", "X-Example", "  "),
    ("trailing line break", "X-Example", "token\r\n"),
    ("leading line break", "X-Example", "\n$TOKEN"),
    ("Latin-1", "X-Example", "café \x80"),
]


def _tree(root: Path) -> dict:
    return {
        str(path.relative_to(root)): path.read_bytes() if path.is_file() else None
        for path in sorted(root.rglob("*"))
    }


class RemoteHeaderValidationTests(unittest.TestCase):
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

    @staticmethod
    def servers(field: str, key: str, value: str) -> dict:
        address = "https://example.com/mcp"
        return {
            "good": {field: address, "headers": {"Authorization": "Bearer $TOKEN"}},
            "bad": {field: address, "headers": {"Accept": "*/*", key: value}},
        }

    def assert_reported(self, result, message: str) -> None:
        self.assertEqual(result.returncode, 1)
        # Only the bad entry is reported, by position and without its content.
        self.assertIn(f"ERROR: [bad] headers entry 2 {message}", result.stderr)
        self.assertEqual(result.stderr.count("ERROR:"), 1)
        self.assertNotIn("private", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_merge_rejects_the_whole_batch_and_writes_nothing(self) -> None:
        # The first config is valid. The second would be backed up and replaced.
        originals = (b'{"theme":"day","mcpServers":{}}\n', b'{"theme":"day",\n')
        for field in ("httpUrl", "url"):
            for label, key, value, message in INVALID:
                for original in originals:
                    with self.subTest(field=field, label=label, original=original), \
                            tempfile.TemporaryDirectory() as directory:
                        path = Path(directory) / "settings.json"
                        path.write_bytes(original)
                        before = _tree(Path(directory))
                        batch = {"mcpServers": self.servers(field, key, value)}
                        result = self.run_cli(json.dumps(batch), "--merge", str(path))
                        self.assert_reported(result, message)
                        self.assertEqual(result.stdout, "")
                        self.assertEqual(_tree(Path(directory)), before)

    def test_check_reports_the_bad_entry(self) -> None:
        for field in ("httpUrl", "url"):
            for label, key, value, message in INVALID:
                with self.subTest(field=field, label=label), \
                        tempfile.TemporaryDirectory() as directory:
                    path = Path(directory) / "settings.json"
                    text = json.dumps({"mcpServers": self.servers(field, key, value)})
                    path.write_text(text, encoding="utf-8")
                    result = self.run_cli("--check", str(path))
                    self.assert_reported(result, message)
                    self.assertEqual(result.stdout, "")
                    self.assertEqual(path.read_text(encoding="utf-8"), text)

    def test_every_bad_entry_is_reported(self) -> None:
        headers = {"Bad Name": "a\nb", "X-Good": "ok", "X-Other": "a\nb"}
        server = {"httpUrl": "https://example.com/mcp", "headers": headers}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            path.write_text(json.dumps({"mcpServers": {"demo": server}}), encoding="utf-8")
            result = self.run_cli("--check", str(path))
        self.assertEqual(result.returncode, 1)
        for text in (f"entry 1 {NAME}", f"entry 1 {VALUE}", f"entry 3 {VALUE}"):
            self.assertIn(text, result.stderr)
        self.assertEqual(result.stderr.count("ERROR:"), 3)

    def test_usable_headers_merge_and_check_unchanged(self) -> None:
        for field in ("httpUrl", "url"):
            for label, key, value in VALID:
                with self.subTest(field=field, label=label), \
                        tempfile.TemporaryDirectory() as directory:
                    path = Path(directory) / "settings.json"
                    path.write_text('{"theme":"day"}', encoding="utf-8")
                    server = {field: "https://example.com/mcp", "headers": {key: value}}
                    result = self.run_cli(
                        json.dumps({"mcpServers": {"demo": server}}), "--merge", str(path)
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    saved = json.loads(path.read_text(encoding="utf-8"))
                    self.assertEqual(
                        saved, {"theme": "day", "mcpServers": {"demo": server}}
                    )
                    check = self.run_cli("--check", str(path))
                    self.assertEqual(check.returncode, 0, check.stderr)

    def test_headers_on_a_stdio_server_are_not_checked(self) -> None:
        # A stdio server never sends them.
        server = {"command": "node", "headers": {"Bad Name": "a\nb"}}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            path.write_text(json.dumps({"mcpServers": {"demo": server}}), encoding="utf-8")
            result = self.run_cli("--check", str(path))
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
