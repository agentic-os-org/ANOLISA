# SPDX-License-Identifier: Apache-2.0
"""Validate finite JSON numbers without publishing unreadable MCP settings."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ai/setup-mcp/scripts/validate_mcp.py"
VALID = '{"mcpServers":{"docs":{"command":"unused"}}}'
NUMBERS = ("NaN", "Infinity", "-Infinity", "1e400")


class FiniteJsonNumbersTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.config = self.root / "settings.json"
        self.backup = self.root / "settings.json.bak"

    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, "-I", "-B", str(SCRIPT), *args, str(self.config)],
            capture_output=True,
            check=False,
            cwd=self.root,
            env={
                "PATH": os.defpath,
                "HOME": str(self.root),
                "XDG_CACHE_HOME": str(self.root / "cache"),
            },
            encoding="utf-8",
            timeout=10,
        )

    def assert_invalid_number(self, result):
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("non-finite JSON number", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_check_rejects_nonfinite_numbers(self):
        for number in NUMBERS:
            with self.subTest(number=number):
                self.config.write_text(
                    '{"mcpServers":{"docs":{"command":"unused","timeout":'
                    + number + "}}}",
                    encoding="utf-8",
                )
                self.assert_invalid_number(self.run_cli("--check"))

    def test_merge_rejects_nonfinite_input_before_creating_config(self):
        for index, number in enumerate(NUMBERS):
            with self.subTest(number=number):
                self.config = self.root / f"new-{index}.json"
                payload = (
                    '{"mcpServers":{"docs":{"command":"unused","timeout":'
                    + number + "}}}"
                )
                self.assert_invalid_number(self.run_cli(payload, "--merge"))
                self.assertFalse(self.config.exists())

    def test_merge_preserves_nonfinite_existing_config_and_old_backup(self):
        self.backup.write_bytes(b"existing backup")
        for number in NUMBERS:
            with self.subTest(number=number):
                previous = b'{"unrelated":' + number.encode() + b'}\n'
                self.config.write_bytes(previous)
                result = self.run_cli(VALID, "--merge")
                self.assert_invalid_number(result)
                self.assertIn("refusing to overwrite", result.stderr)
                self.assertEqual(self.config.read_bytes(), previous)
                self.assertEqual(self.backup.read_bytes(), b"existing backup")

    def test_lossy_decimals_cannot_change_existing_settings(self) -> None:
        self.backup.write_bytes(b"existing backup")
        for number in ("9007199254740993.0", "0.1234567890123456789", "1e-400"):
            with self.subTest(number=number):
                original = ('{"other":{"value":' + number + "}}").encode()
                self.config.write_bytes(original)
                for args in (("--check",), (VALID, "--merge")):
                    result = self.run_cli(*args)
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn("lose precision", result.stderr)
                    self.assertNotIn(number, result.stderr)
                    self.assertEqual(result.stdout, "")
                    self.assertEqual(self.config.read_bytes(), original)
                    self.assertEqual(self.backup.read_bytes(), b"existing backup")

    def test_lossy_input_rejected_before_file_creation(self) -> None:
        payload = '{"mcpServers":{"docs":{"command":"local","timeout":1e-400}}}'
        result = self.run_cli(payload, "--merge")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("lose precision", result.stderr)
        self.assertFalse(self.config.exists())
        self.assertFalse(self.backup.exists())

    def test_regular_numbers_and_string_values_are_preserved(self):
        previous = (
            '{"unrelated":{"small":1.2500e-30,"large":1.7976931348623157e308,'
            '"fraction":0.1,"zero":-0.0,"subnormal":5e-324,'
            '"integer":9223372036854775807,"label":"NaN"}}'
        )
        self.config.write_text(previous, encoding="utf-8")
        result = self.run_cli(
            '{"mcpServers":{"docs":{"command":"unused","timeout":1200}}}',
            "--merge",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        merged = json.loads(self.config.read_text(encoding="utf-8"))
        self.assertEqual(merged["unrelated"], json.loads(previous)["unrelated"])
        self.assertEqual(merged["mcpServers"]["docs"]["timeout"], 1200)
        self.assertEqual(self.run_cli("--check").returncode, 0)

    def test_oversized_integers_fail_closed_and_preserve_files(self) -> None:
        limit = sys.get_int_max_str_digits() if hasattr(sys, "get_int_max_str_digits") else 4300
        self.backup.write_bytes(b"existing backup")
        for token in ("9" * (limit + 1), "-" + ("9" * (limit + 1))):
            with self.subTest(sign="neg" if token.startswith("-") else "pos"):
                input_payload = (
                    '{"mcpServers":{"docs":{"command":"unused","timeout":' + token + "}}}"
                )
                self.config.write_text(VALID, encoding="utf-8")
                in_res = self.run_cli(input_payload, "--merge")
                self.assertEqual(in_res.returncode, 1, in_res.stdout + in_res.stderr)
                self.assertIn("JSON integer is out of range", in_res.stderr)
                self.assertNotIn("Traceback", in_res.stderr)
                self.assertEqual(in_res.stdout, "")
                self.assertEqual(self.config.read_text(encoding="utf-8"), VALID)
                self.assertEqual(self.backup.read_bytes(), b"existing backup")

                raw = ('{"other":{"id":' + token + "}}").encode("utf-8")
                self.config.write_bytes(raw)
                for args in (("--check",), (VALID, "--merge")):
                    res = self.run_cli(*args)
                    self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
                    self.assertIn("JSON integer is out of range", res.stderr)
                    self.assertNotIn("Traceback", res.stderr)
                    self.assertEqual(res.stdout, "")
                    self.assertEqual(self.config.read_bytes(), raw)
                    self.assertEqual(self.backup.read_bytes(), b"existing backup")


if __name__ == "__main__":
    unittest.main()
