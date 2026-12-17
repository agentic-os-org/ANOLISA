# SPDX-License-Identifier: Apache-2.0
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ai/setup-mcp/scripts/validate_mcp.py"
VALID = '{"mcpServers":{"x":{"command":"x"}}}'
BAD_VALUE = r'{"mcpServers":{"x":{"command":"\ud800"}}}'
BAD_KEY = r'{"mcpServers":{"\ud800":{"command":"x"}}}'
BAD_NESTED = r'{"mcpServers":{"x":{"command":"x","args":["\udfff"]}}}'
SENTINEL = '{"mcpServers":{"old":{"command":"old"}}}'


class ValidateMcpUnicodeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.cfg = self.dir / "config.json"
        self.backup = self.dir / "config.json.bak"

    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, "-I", "-B", str(SCRIPT), *args],
            cwd=self.dir,
            env={"HOME": str(self.dir), "PATH": os.defpath},
            encoding="utf-8",
            timeout=10,
            capture_output=True,
            check=False,
        )

    def snapshot(self):
        return {
            p.name: p.read_bytes()
            for p in self.dir.iterdir()
            if p.is_file()
        }

    def assert_rejected(self, result, before):
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 1, output)
        self.assertIn("unpaired Unicode surrogate", result.stderr)
        self.assertNotIn("Traceback", output)
        self.assertEqual(self.snapshot(), before)

    def test_merge_rejects_bad_input_without_changes(self):
        for bad in (BAD_VALUE, BAD_KEY, BAD_NESTED):
            with self.subTest(bad=bad):
                self.cfg.write_text(SENTINEL, encoding="utf-8")
                self.backup.write_bytes(b"backup-sentinel")
                before = self.snapshot()
                self.assert_rejected(
                    self.run_cli(bad, "--merge", str(self.cfg)), before
                )

    def test_merge_rejects_existing_bad_config_without_changes(self):
        for bad in (BAD_VALUE, BAD_KEY, BAD_NESTED):
            with self.subTest(bad=bad):
                self.cfg.write_text(bad, encoding="utf-8")
                self.backup.write_bytes(b"backup-sentinel")
                before = self.snapshot()
                self.assert_rejected(
                    self.run_cli(VALID, "--merge", str(self.cfg)), before
                )

    def test_check_rejects_bad_config_without_changes(self):
        for bad in (BAD_VALUE, BAD_KEY, BAD_NESTED):
            with self.subTest(bad=bad):
                self.cfg.write_text(bad, encoding="utf-8")
                self.backup.write_bytes(b"backup-sentinel")
                before = self.snapshot()
                self.assert_rejected(self.run_cli("--check", str(self.cfg)), before)

    def test_reject_before_backup_then_retry_with_literal_escape(self):
        self.cfg.write_bytes(b"{")
        before = self.snapshot()
        self.assert_rejected(
            self.run_cli(BAD_VALUE, "--merge", str(self.cfg)), before
        )
        literal = r'{"mcpServers":{"x":{"command":"x","args":["\\ud800"]}}}'
        result = self.run_cli(literal, "--merge", str(self.cfg))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.backup.read_bytes(), b"{")
        self.assertEqual(json.loads(self.cfg.read_text(encoding="utf-8")), json.loads(literal))

    def test_valid_pair_and_chinese_merge_and_check(self):
        self.cfg.write_text(SENTINEL, encoding="utf-8")
        payload = r'{"mcpServers":{"x":{"command":"x","args":["\ud83d\ude00","中文"]}}}'
        result = self.run_cli(payload, "--merge", str(self.cfg))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        data = json.loads(self.cfg.read_text(encoding="utf-8"))
        self.assertEqual(data["mcpServers"]["x"]["args"], ["😀", "中文"])
        result = self.run_cli("--check", str(self.cfg))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_check_accepts_520_level_nested_arrays(self):
        deep = "[" * 520 + '"ok"' + "]" * 520
        self.cfg.write_text(
            '{"mcpServers":{"x":{"command":"x"}},"nested":' + deep + "}",
            encoding="utf-8",
        )
        result = self.run_cli("--check", str(self.cfg))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
