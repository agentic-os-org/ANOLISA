# SPDX-License-Identifier: Apache-2.0
"""Exercise duplicate JSON keys before the MCP merge can discard settings."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ai/setup-mcp/scripts/validate_mcp.py"
VALID = '{"mcpServers":{"docs":{"command":"new"}}}'
REPEATED = (
    '{"mcpServers":{"docs":{"command":"old"}},'
    '"mcpServers":{"search":{"command":"search"}}}'
)


class DuplicateKeyTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.config = Path(temp.name) / "settings.json"

    def run_cli(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args, str(self.config)],
            capture_output=True,
            check=False,
            text=True,
            encoding="utf-8",
        )

    def assert_rejected(self, result: subprocess.CompletedProcess, key: str) -> None:
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(f"duplicate JSON key '{key}'", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_merge_preserves_existing_file_and_backup(self) -> None:
        self.config.write_bytes(REPEATED.encode())
        backup = self.config.with_suffix(".json.bak")
        backup.write_bytes(b"previous backup")
        result = self.run_cli('{"mcpServers":{"echo":{"command":"echo"}}}', "--merge")
        self.assert_rejected(result, "mcpServers")
        self.assertIn(str(self.config), result.stderr)
        self.assertEqual(self.config.read_bytes(), REPEATED.encode())
        self.assertEqual(backup.read_bytes(), b"previous backup")

    def test_merge_rejects_duplicate_input_before_creating_file(self) -> None:
        payload = r'{"mcpServers":{"docs":{"command":"a"},"d\u006fcs":{"command":"b"}}}'
        self.assert_rejected(self.run_cli(payload, "--merge"), "docs")
        self.assertFalse(self.config.exists())

    def test_check_rejects_nested_duplicate_without_printing_values(self) -> None:
        self.config.write_text(
            '{"mcpServers":{"s":{"command":"run","env":{"X":"one","X":"two"}}}}',
            encoding="utf-8",
        )
        result = self.run_cli("--check")
        self.assert_rejected(result, "X")
        self.assertNotIn("one", result.stderr)
        self.assertNotIn("two", result.stderr)

    def test_same_name_across_documents_still_updates_server(self) -> None:
        original = {"docs": {"command": "old"}, "other": {"command": "keep"}}
        self.config.write_text(json.dumps({"mcpServers": original}), encoding="utf-8")
        result = self.run_cli(VALID, "--merge")
        self.assertEqual(result.returncode, 0, result.stderr)
        original["docs"]["command"] = "new"
        self.assertEqual(json.loads(self.config.read_text())["mcpServers"], original)
        self.assertEqual(self.run_cli("--check").returncode, 0)

    def test_trailing_separator_does_not_bypass_duplicate_key_guard(self) -> None:
        self.config.write_bytes(REPEATED.encode())
        backup = self.config.with_suffix(".json.bak")
        backup.write_bytes(b"previous backup")
        trailing = f"{self.config}{os.sep}"
        for args in ((VALID, "--merge", trailing), ("--check", trailing)):
            with self.subTest(args=args):
                result = subprocess.run(
                    [sys.executable, "-B", str(SCRIPT), *args],
                    capture_output=True,
                    check=False,
                    text=True,
                    encoding="utf-8",
                )
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("Config path must be a file path, not a directory", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertEqual(self.config.read_bytes(), REPEATED.encode())
                self.assertEqual(backup.read_bytes(), b"previous backup")


if __name__ == "__main__":
    unittest.main()
