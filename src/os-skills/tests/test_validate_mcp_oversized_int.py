# SPDX-License-Identifier: Apache-2.0
"""Regression tests for oversized JSON integer handling in validate_mcp.py."""

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "ai/setup-mcp/scripts/validate_mcp.py"
VALID_MERGE_PAYLOAD = '{"mcpServers":{"docs":{"command":"npx","args":["-y","docs"]}}}'
SENTINEL_CONFIG = b'{"mcpServers":{"existing":{"command":"node"}},"keep":true}\n'
SENTINEL_BACKUP = b"preserved-previous-backup-content\n"
LIMIT_DIGITS = sys.get_int_max_str_digits() if hasattr(sys, "get_int_max_str_digits") else 4300
OVERSIZED_POS = "9" * (LIMIT_DIGITS + 1)
OVERSIZED_NEG = "-" + ("8" * (LIMIT_DIGITS + 1))
BOUNDARY_POS = "7" * LIMIT_DIGITS
BOUNDARY_NEG = "-" + ("6" * LIMIT_DIGITS)


def _load_validate_mcp():
    spec = importlib.util.spec_from_file_location("validate_mcp_oversized_int", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class OversizedJsonIntegerTests(unittest.TestCase):
    """Ensure oversized JSON integer tokens fail closed without tracebacks."""

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.root = Path(self._tmpdir.name)
        self.config = self.root / "settings.json"
        self.backup = self.root / "settings.json.bak"

    def _run_cli(self, *args: str) -> subprocess.CompletedProcess:
        env = {"PATH": os.defpath, "HOME": str(self.root), "XDG_CACHE_HOME": str(self.root / "cache")}
        return subprocess.run(
            [sys.executable, "-I", "-B", str(SCRIPT), *args],
            capture_output=True, check=False, cwd=self.root, env=env, encoding="utf-8", timeout=15,
        )

    def _dir_snapshot(self) -> dict:
        return {entry.name: entry.read_bytes() for entry in sorted(self.root.iterdir()) if entry.is_file()}

    def _assert_oversized_rejected(
        self, result: subprocess.CompletedProcess, forbidden_digits: str, expected_snapshot: dict
    ) -> subprocess.CompletedProcess:
        combined = result.stdout + result.stderr
        self.assertEqual(result.returncode, 1, combined)
        self.assertEqual(result.stdout, "", combined)
        self.assertIn("ERROR:", result.stderr)
        self.assertIn("JSON integer is out of range", result.stderr)
        self.assertNotIn("Traceback", combined)
        self.assertNotIn("ValueError", combined)
        self.assertNotIn(forbidden_digits[:64], combined)
        self.assertEqual(self._dir_snapshot(), expected_snapshot)
        return result

    def _run_expect_rejected(self, forbidden_digits: str, *args: str) -> subprocess.CompletedProcess:
        before = self._dir_snapshot()
        return self._assert_oversized_rejected(self._run_cli(*args), forbidden_digits, before)

    def test_checked_int_helper_and_decode_options_registration(self) -> None:
        module = _load_validate_mcp()
        self.assertIs(module._JSON_DECODE_OPTIONS.get("parse_int"), module._checked_int)
        self.assertEqual(module._checked_int("0"), 0)
        self.assertEqual(module._checked_int("-42"), -42)
        self.assertEqual(module._checked_int(BOUNDARY_POS), int(BOUNDARY_POS))
        self.assertEqual(module._checked_int(BOUNDARY_NEG), int(BOUNDARY_NEG))
        if LIMIT_DIGITS > 0:
            with self.assertRaises(module._JSONNumberError) as ctx:
                module._checked_int(OVERSIZED_POS)
            self.assertEqual(str(ctx.exception), "JSON integer is out of range")
            self.assertIsNone(ctx.exception.__cause__)

    def test_merge_rejects_oversized_input_before_creating_or_touching_files(self) -> None:
        payloads = (
            ("positive-timeout", '{"mcpServers":{"docs":{"command":"npx","timeout":' + OVERSIZED_POS + "}}}", OVERSIZED_POS),
            ("negative-nested", '{"mcpServers":{"docs":{"command":"npx"}},"meta":[1,' + OVERSIZED_NEG + "]}", OVERSIZED_NEG),
        )
        for label, payload, token in payloads:
            with self.subTest(case=f"{label}-new-config"):
                target = self.root / f"fresh-{label}.json"
                self._run_expect_rejected(token, payload, "--merge", str(target))
                self.assertFalse(target.exists())
        self.config.write_bytes(SENTINEL_CONFIG)
        self.backup.write_bytes(SENTINEL_BACKUP)
        for label, payload, token in payloads:
            with self.subTest(case=f"{label}-existing-config"):
                self._run_expect_rejected(token, payload, "--merge", str(self.config))
                self.assertEqual(self.config.read_bytes(), SENTINEL_CONFIG)
                self.assertEqual(self.backup.read_bytes(), SENTINEL_BACKUP)

    def test_merge_rejects_oversized_input_before_malformed_backup_recovery(self) -> None:
        malformed = b'{"mcpServers": {"broken": '
        self.config.write_bytes(malformed)
        payload = '{"mcpServers":{"docs":{"command":"npx","timeout":' + OVERSIZED_POS + "}}}"
        self._run_expect_rejected(OVERSIZED_POS, payload, "--merge", str(self.config))
        self.assertFalse(self.backup.exists())
        retry = self._run_cli(VALID_MERGE_PAYLOAD, "--merge", str(self.config))
        self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
        self.assertEqual(self.backup.read_bytes(), malformed)

    def test_merge_preserves_existing_config_and_backup_on_oversized_existing_int(self) -> None:
        self.backup.write_bytes(SENTINEL_BACKUP)
        cases = (
            ("unrelated-positive", ('{"unrelated":' + OVERSIZED_POS + "}\n").encode("utf-8"), OVERSIZED_POS),
            ("server-negative", ('{"mcpServers":{"old":{"command":"node","timeout":' + OVERSIZED_NEG + "}}}\n").encode("utf-8"), OVERSIZED_NEG),
            ("nested-list", ('{"mcpServers":{"old":{"command":"node"}},"ids":[[0,' + OVERSIZED_POS + "]]}\n").encode("utf-8"), OVERSIZED_POS),
        )
        for label, raw_config, token in cases:
            with self.subTest(case=label):
                self.config.write_bytes(raw_config)
                result = self._run_expect_rejected(token, VALID_MERGE_PAYLOAD, "--merge", str(self.config))
                self.assertIn("refusing to overwrite", result.stderr)
                self.assertEqual(self.config.read_bytes(), raw_config)
                self.assertEqual(self.backup.read_bytes(), SENTINEL_BACKUP)

    def test_check_rejects_oversized_int_cleanly_without_traceback(self) -> None:
        self.backup.write_bytes(SENTINEL_BACKUP)
        cases = (
            ("positive-field", ('{"mcpServers":{"docs":{"command":"npx","timeout":' + OVERSIZED_POS + "}}}\n").encode("utf-8"), OVERSIZED_POS),
            ("negative-unrelated", ('{"mcpServers":{"docs":{"command":"npx"}},"extra":' + OVERSIZED_NEG + "}\n").encode("utf-8"), OVERSIZED_NEG),
        )
        for label, raw_config, token in cases:
            with self.subTest(case=label):
                self.config.write_bytes(raw_config)
                self._run_expect_rejected(token, "--check", str(self.config))
                self.assertEqual(self.config.read_bytes(), raw_config)
                self.assertEqual(self.backup.read_bytes(), SENTINEL_BACKUP)

    def test_boundary_valid_large_integers_and_long_digit_strings_are_preserved(self) -> None:
        long_digit_string = "9" * (LIMIT_DIGITS + 25)
        initial = '{"unrelated":{"pos":' + BOUNDARY_POS + ',"neg":' + BOUNDARY_NEG + ',"as_string":"' + long_digit_string + '"}}'
        self.config.write_text(initial, encoding="utf-8")
        merge_res = self._run_cli('{"mcpServers":{"docs":{"command":"npx","timeout":' + BOUNDARY_POS + "}}}", "--merge", str(self.config))
        self.assertEqual(merge_res.returncode, 0, merge_res.stdout + merge_res.stderr)
        self.assertNotIn("Traceback", merge_res.stderr)
        merged = json.loads(self.config.read_text(encoding="utf-8"))
        self.assertEqual(merged["unrelated"], {"pos": int(BOUNDARY_POS), "neg": int(BOUNDARY_NEG), "as_string": long_digit_string})
        self.assertEqual(merged["mcpServers"]["docs"]["timeout"], int(BOUNDARY_POS))
        check_res = self._run_cli("--check", str(self.config))
        self.assertEqual(check_res.returncode, 0, check_res.stdout + check_res.stderr)
        self.assertIn("OK: 1 server(s)", check_res.stdout)

    @unittest.skipUnless(hasattr(sys, "set_int_max_str_digits"), "Python lacks sys.set_int_max_str_digits")
    def test_custom_int_max_str_digits_limit_is_honored_dynamically(self) -> None:
        def run_with_limit(limit: int, *cli_args: str) -> subprocess.CompletedProcess:
            runner = (
                f"import runpy, sys\nsys.set_int_max_str_digits({limit})\n"
                f"sys.argv = [{str(SCRIPT)!r}, *{list(cli_args)!r}]\n"
                f"runpy.run_path({str(SCRIPT)!r}, run_name='__main__')\n"
            )
            return subprocess.run([sys.executable, "-I", "-B", "-c", runner], capture_output=True, check=False, cwd=self.root, encoding="utf-8", timeout=15)
        ok_res = run_with_limit(640, '{"mcpServers":{"docs":{"command":"npx","timeout":' + ("5" * 640) + "}}}", "--merge", str(self.config))
        self.assertEqual(ok_res.returncode, 0, ok_res.stdout + ok_res.stderr)
        before = self._dir_snapshot()
        too_big = "5" * 641
        bad_res = run_with_limit(640, '{"mcpServers":{"docs":{"command":"npx","timeout":' + too_big + "}}}", "--merge", str(self.config))
        self._assert_oversized_rejected(bad_res, too_big, before)


if __name__ == "__main__":
    unittest.main()
