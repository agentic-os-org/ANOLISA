#!/usr/bin/env python3
"""Regression tests for non-object openclaw.json root rejection (#3630).

Loads `install_openclaw.py` directly (stdlib only) and verifies `apply_config`
exits cleanly without mutating or backing up existing files whose JSON root is
not an object.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from codecs import BOM_UTF8
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.dont_write_bytecode = True

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "install-openclaw"
    / "scripts"
    / "install_openclaw.py"
)


def _load_installer():
    spec = importlib.util.spec_from_file_location("install_openclaw_config_root", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class TestNonObjectOpenClawConfigRoot(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.ioc = _load_installer()

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="openclaw-root-")
        self.addCleanup(self.tmp.cleanup)
        self.config_path = Path(self.tmp.name) / "openclaw.json"
        self.backup_path = self.config_path.with_name("openclaw.json.bak")
        self.tmp_path = self.config_path.with_name("openclaw.json.tmp")
        self.new_config = {"models": {"mode": "merge"}}

    def test_non_object_roots_exit_cleanly_and_leave_file_untouched(self) -> None:
        cases = (
            ("null", "null"),
            ("[]", "an array"),
            ("[1, 2]", "an array"),
            ('"text"', "a string"),
            ("true", "a boolean"),
            ("42", "a number"),
        )
        for raw, shape in cases:
            with self.subTest(raw=raw):
                self.config_path.write_text(raw, encoding="utf-8")
                with redirect_stdout(io.StringIO()):
                    with self.assertRaises(SystemExit) as raised:
                        self.ioc.apply_config(self.new_config, self.config_path)
                message = str(raised.exception)
                self.assertIn(str(self.config_path), message)
                self.assertIn("object", message)
                self.assertIn(shape, message)
                self.assertEqual(self.config_path.read_text(encoding="utf-8"), raw)
                self.assertFalse(self.backup_path.exists())
                self.assertFalse(self.tmp_path.exists())

    def test_valid_object_root_still_merges_and_backs_up(self) -> None:
        self.config_path.write_text('{"gateway": {"port": 18789}}', encoding="utf-8")
        with redirect_stdout(io.StringIO()):
            self.ioc.apply_config(self.new_config, self.config_path)
        merged = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.assertEqual(merged["gateway"], {"port": 18789})
        self.assertEqual(merged["models"], {"mode": "merge"})
        self.assertTrue(self.backup_path.exists())

    def test_utf8_bom_preserves_content_and_original_backup(self) -> None:
        label = "alpha\ufeff测试"
        text = json.dumps({"label": label}, ensure_ascii=False) + "\r\n"
        raw = BOM_UTF8 + text.encode("utf-8")
        self.config_path.write_bytes(raw)
        with redirect_stdout(io.StringIO()):
            self.ioc.apply_config(self.new_config, self.config_path)
        merged = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.assertEqual(merged, {"label": label, **self.new_config})
        self.assertEqual(self.backup_path.read_bytes(), raw)

    def test_invalid_bom_inputs_leave_the_config_untouched(self) -> None:
        cases = (
            (BOM_UTF8 + b"{", f"Invalid JSON in {self.config_path}"),
            (BOM_UTF8 + BOM_UTF8 + b"{}", f"Invalid JSON in {self.config_path}"),
            (BOM_UTF8 + b'{"label":"\xff"}', f"Cannot decode {self.config_path} as UTF-8"),
            ("{}".encode("utf-16"), f"Cannot decode {self.config_path} as UTF-8"),
        )
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.config_path.write_bytes(raw)
                with redirect_stdout(io.StringIO()):
                    with self.assertRaises(SystemExit) as err:
                        self.ioc.apply_config(self.new_config, self.config_path)
                self.assertIn(expected, str(err.exception))
                self.assertEqual(self.config_path.read_bytes(), raw)
                self.assertFalse(self.backup_path.exists())

    def test_undecodable_configs_are_reported_as_decode_errors(self) -> None:
        cases = (
            b'{"label":"\xc3\x28"}',
            b'{"label":"\x80"}',
            b'{"label":"\xe4\xb8"}',
            b'{"label":"\xed\xa0\x80"}',
            BOM_UTF8 + b'{"label":"\xf5\x80\x80\x80"}',
        )
        for raw in cases:
            with self.subTest(raw=raw):
                self.config_path.write_bytes(raw)
                with redirect_stdout(io.StringIO()):
                    with self.assertRaises(SystemExit) as err:
                        self.ioc.apply_config(self.new_config, self.config_path)
                message = str(err.exception)
                self.assertIn(f"Cannot decode {self.config_path} as UTF-8", message)
                self.assertNotIn(f"Invalid JSON in {self.config_path}", message)
                self.assertIn("Fix the file, then rerun the installer.", message)
                self.assertEqual(self.config_path.read_bytes(), raw)
                self.assertFalse(self.backup_path.exists())

    def test_truncated_json_still_reports_invalid_json(self) -> None:
        raw = b'{"models": {"mode": "merge"}'
        self.config_path.write_bytes(raw)
        with redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit) as err:
                self.ioc.apply_config(self.new_config, self.config_path)
        message = str(err.exception)
        self.assertIn(f"Invalid JSON in {self.config_path}", message)
        self.assertNotIn("Cannot decode", message)
        self.assertEqual(self.config_path.read_bytes(), raw)

    def test_dry_run_skips_reading_non_object_root(self) -> None:
        self.config_path.write_text("[1, 2]", encoding="utf-8")
        with redirect_stdout(io.StringIO()):
            self.ioc.apply_config(self.new_config, self.config_path, dry_run=True)
        self.assertEqual(self.config_path.read_text(encoding="utf-8"), "[1, 2]")
        self.assertFalse(self.backup_path.exists())

    def test_build_and_apply_config_trims_api_key_and_preserves_existing_root(self) -> None:
        original = '{"gateway": {"port": 18789}}'
        self.config_path.write_text(original, encoding="utf-8")
        argv = ["install_openclaw.py", "--api-key", "  trimmed-key-fixture \r\n"]
        with patch.object(sys, "argv", argv), patch.dict(os.environ, {}, clear=True):
            generated, metadata = self.ioc.build_config(self.ioc.parse_args())
        with redirect_stdout(io.StringIO()):
            self.ioc.apply_config(generated, self.config_path)
        merged = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.assertEqual(merged["gateway"]["port"], 18789)
        self.assertEqual(merged["models"]["providers"]["bailian"]["apiKey"], "trimmed-key-fixture")
        self.assertEqual(metadata["api_key"], "trimmed-key-fixture")
        self.assertEqual(self.backup_path.read_text(encoding="utf-8"), original)

    def test_invalid_control_char_api_key_fails_before_touching_existing_config(self) -> None:
        original = '{"gateway": {"port": 18789}}'
        self.config_path.write_text(original, encoding="utf-8")
        argv = ["install_openclaw.py", "--api-key", "bad-secret\x00tail"]
        with patch.object(sys, "argv", argv), patch.dict(os.environ, {}, clear=True), self.assertRaises(SystemExit) as raised:
            self.ioc.build_config(self.ioc.parse_args())
        self.assertNotIn("bad-secret", str(raised.exception))
        self.assertEqual(self.config_path.read_text(encoding="utf-8"), original)
        self.assertFalse(self.backup_path.exists())

    def test_invalid_token_bounds_fail_before_touching_existing_config(self) -> None:
        original = '{"gateway": {"port": 18789}}'
        self.config_path.write_text(original, encoding="utf-8")
        for extra_flags, expected_flag in (
            (["--context-window", "0"], "--context-window"), (["--max-tokens", "-1"], "--max-tokens"),
            (["--model-id", "custom-lab", "--context-window", "32768"], "--max-tokens"),
        ):
            argv = ["install_openclaw.py", "--api-key", "test-placeholder-key", *extra_flags]
            with self.subTest(extra_flags=extra_flags), patch.object(sys, "argv", argv), patch.dict(os.environ, {}, clear=True), self.assertRaises(SystemExit) as raised:
                self.ioc.build_config(self.ioc.parse_args())
            self.assertIn(expected_flag, str(raised.exception))
            self.assertEqual(self.config_path.read_text(encoding="utf-8"), original)
            self.assertFalse(self.backup_path.exists())
        builtin_argv = ["install_openclaw.py", "--api-key", "test-placeholder-key", "--context-window", "32768"]
        with patch.object(sys, "argv", builtin_argv), patch.dict(os.environ, {}, clear=True):
            generated, _metadata = self.ioc.build_config(self.ioc.parse_args())
        with redirect_stdout(io.StringIO()):
            self.ioc.apply_config(generated, self.config_path)
        merged = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.assertEqual(merged["gateway"]["port"], 18789)
        self.assertEqual(merged["models"]["providers"]["bailian"]["models"][0]["contextWindow"], 1000000)

    def test_deeply_nested_existing_config_rejected_without_touching_files(self) -> None:
        secret = "root-test-secret-placeholder"
        cases = (
            ('{"token": "' + secret + '", "deep": ' + '{"a":' * 1500 + "{}" + "}" * 1500 + "}").encode("utf-8"),
            BOM_UTF8 + ('{"token": "' + secret + '", "deep": ' + "[" * 1500 + "]" * 1500 + "}").encode("utf-8"),
        )
        for raw in cases:
            with self.subTest(prefix=raw[:40]):
                self.config_path.write_bytes(raw)
                self.backup_path.unlink(missing_ok=True)
                with redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as raised:
                    self.ioc.apply_config(self.new_config, self.config_path)
                self.assertIn(str(self.config_path), str(raised.exception))
                self.assertIn("nesting is too deep", str(raised.exception))
                self.assertNotIn(secret, str(raised.exception))
                self.assertEqual(self.config_path.read_bytes(), raw)
                self.assertEqual(list(Path(self.tmp.name).iterdir()), [self.config_path])

    def test_deeply_nested_write_payload_preserves_existing_config_and_backup(self) -> None:
        original, old_backup = b'{"gateway": {"port": 18789}}', b'{"gateway": {"port": 18788}}'
        self.config_path.write_bytes(original)
        self.backup_path.write_bytes(old_backup)
        deep_value = {}
        for _ in range(sys.getrecursionlimit() + 50):
            deep_value = {"node": deep_value}
        with redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as raised:
            self.ioc.apply_config({"deep": deep_value}, self.config_path)
        self.assertIn(f"Cannot write OpenClaw config {self.config_path}", str(raised.exception))
        self.assertIn("config nesting is too deep", str(raised.exception))
        self.assertEqual(self.config_path.read_bytes(), original)
        self.assertEqual(self.backup_path.read_bytes(), old_backup)
        self.assertEqual(set(Path(self.tmp.name).iterdir()), {self.config_path, self.backup_path})


if __name__ == "__main__":
    unittest.main()
