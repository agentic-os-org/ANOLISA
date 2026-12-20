# SPDX-License-Identifier: Apache-2.0
"""An existing config that cannot be rewritten faithfully must be left alone."""

import contextlib
import io
import json
import math
import os
import runpy
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai/install-openclaw/scripts/install_openclaw.py"
)
BOM = b"\xef\xbb\xbf"
OLD_BACKUP = b'{"previous": true}'
SECRET = "existing-secret-placeholder"


class StrictConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.config = self.root / "openclaw.json"
        self.backup = self.root / "openclaw.json.bak"

    def _install(self, *extra_args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [
                sys.executable, "-B", str(SCRIPT),
                "--config", str(self.config),
                "--api-key", "new-key-placeholder",
                "--skip-install-openclaw", "--skip-gateway", "--skip-preflight",
                *extra_args,
            ],
            env={"HOME": str(self.root), "PATH": os.defpath, "PYTHONUTF8": "1"},
            capture_output=True,
            check=False,
            encoding="utf-8",
            timeout=30,
        )

    def _assert_rejected(self, raw: bytes, reason: str) -> None:
        """Run on `raw`, with and without an older backup; nothing may change."""
        for backup in (None, OLD_BACKUP):
            with self.subTest(raw=raw[:80], backup=backup is not None):
                self.config.write_bytes(raw)
                self.backup.unlink(missing_ok=True)
                if backup is not None:
                    self.backup.write_bytes(backup)
                before = {p.name: p.read_bytes() for p in self.root.iterdir()}

                result = self._install()

                self.assertEqual(
                    {p.name: p.read_bytes() for p in self.root.iterdir()}, before
                )
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(reason, result.stderr)
                self.assertIn(str(self.config), result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertNotIn("Config written", result.stdout)
                for private in (SECRET, "privateName", "1e400", "999"):
                    self.assertNotIn(private, result.stdout + result.stderr)

    def test_numbers_that_are_not_finite_are_rejected(self) -> None:
        for number in ("1e400", "-1e999", "NaN", "Infinity", "-Infinity"):
            for value in (number, f'[{{"deep": [1, {number}]}}]'):
                self._assert_rejected(
                    f'{{"token": "{SECRET}", "privateName": {value}}}'.encode(),
                    "not finite",
                )

    def test_duplicate_keys_are_rejected(self) -> None:
        for raw in (
            f'{{"privateName": "{SECRET}", "privateName": 2}}',
            f'{{"a": [{{"privateName": "{SECRET}", "privateName": "{SECRET}"}}]}}',
            # The same name once its escape is decoded.
            f'{{"a": {{"privateName": "{SECRET}", "priv\\u0061teName": false}}}}',
            # This run would replace the value, but the rest would still be lost.
            f'{{"models": {{"x": "{SECRET}"}}, "models": {{"mode": "merge"}}}}',
        ):
            self._assert_rejected(raw.encode(), "duplicate object key")

    def test_a_byte_order_mark_does_not_bypass_the_checks(self) -> None:
        self._assert_rejected(BOM + b'{"privateName": 1e400}', "not finite")
        self._assert_rejected(
            BOM + b'{"privateName": 1, "privateName": 2}', "duplicate object key"
        )

    @unittest.skipUnless(
        hasattr(sys, "get_int_max_str_digits"), "this Python reads integers of any size"
    )
    def test_an_integer_python_refuses_to_read_is_rejected(self) -> None:
        self._assert_rejected(b'{"privateName": 1' + b"0" * 5000 + b"}", "digits")

    def test_valid_configs_still_merge(self) -> None:
        existing = {
            "demo": {
                "largest": 1.7976931348623157e308,
                "lowest": -1.7976931348623157e308,
                "smallest": 5e-324,
                "exponent": 1e3,
                "integer": 10**400,
                "text": ["NaN", "Infinity", "1e400", "\u4f60\u597d"],
                # One name used in separate objects is not a duplicate.
                "left": {"name": 1},
                "right": {"name": 2},
            },
            "gateway": {"port": 1234},
        }
        for prefix in (b"", BOM):
            with self.subTest(bom=bool(prefix)):
                raw = prefix + json.dumps(existing, ensure_ascii=False).encode()
                self.config.write_bytes(raw)
                self.backup.write_bytes(OLD_BACKUP)

                result = self._install()

                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                saved = json.loads(self.config.read_text(encoding="utf-8"))
                self.assertEqual(saved["demo"], existing["demo"])
                self.assertEqual(saved["gateway"]["port"], 1234)
                self.assertEqual(saved["gateway"]["mode"], "local")
                self.assertEqual(self.backup.read_bytes(), raw)
                self.assertEqual(
                    set(self.root.iterdir()), {self.config, self.backup}
                )
                if os.name == "posix":
                    for path in (self.config, self.backup):
                        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_a_rejected_update_releases_the_lock(self) -> None:
        apply_config = runpy.run_path(str(SCRIPT))["apply_config"]
        self.config.write_bytes(b'{"a": 1, "a": 2}')
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(SystemExit, "duplicate object key"):
                apply_config({"b": 3}, self.config)
            self.config.write_bytes(b'{"a": 1}')
            apply_config({"b": 3}, self.config)
        self.assertEqual(json.loads(self.config.read_bytes()), {"a": 1, "b": 3})

    def test_new_settings_are_also_saved_as_standard_json(self) -> None:
        apply_config = runpy.run_path(str(SCRIPT))["apply_config"]
        current = b'{"a": 1}'
        for number in (math.inf, -math.inf, math.nan):
            with self.subTest(number=number):
                self.config.write_bytes(current)
                self.backup.write_bytes(OLD_BACKUP)
                with contextlib.redirect_stdout(io.StringIO()):
                    with self.assertRaisesRegex(SystemExit, "not finite"):
                        apply_config({"b": [number]}, self.config)
                self.assertEqual(self.config.read_bytes(), current)
                self.assertEqual(self.backup.read_bytes(), OLD_BACKUP)
                self.assertEqual(
                    set(self.root.iterdir()), {self.config, self.backup}
                )

    def test_floats_that_would_lose_precision_are_rejected(self) -> None:
        # Finite tokens that the binary64 parse turns into a different number:
        # rounding, overflow of the significand, and values that underflow.
        for number in (
            "0.1234567890123456789",
            "9007199254740993.0",
            "1e-400",
            "-1e-400",
            "4.9406564584124654e-324",
            "2.2250738585072011e-308",
            "1e-1000000000000",
        ):
            for value in (number, f'[{{"deep": [1, {number}]}}]'):
                self._assert_rejected(
                    f'{{"token": "{SECRET}", "privateName": {value}}}'.encode(),
                    "precision",
                )

    def test_exact_float_spellings_still_merge(self) -> None:
        # Equivalent spellings and extreme values that survive the JSON
        # writer unchanged must keep working.
        raw = (
            b'{"token": "existing-secret-placeholder", '
            b'"exact": [0.5, -0.0, 0e0, 5E-324, 1.7976931348623157e+308, '
            b'-1.7976931348623157e+308, 1.0, 1e3, 100.0e-2, 0.0001]}'
        )
        self.config.write_bytes(raw)
        result = self._install()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        saved = json.loads(self.config.read_text(encoding="utf-8"))
        self.assertEqual(
            saved["exact"],
            [0.5, -0.0, 0.0, 5e-324, 1.7976931348623157e308,
             -1.7976931348623157e308, 1.0, 1e3, 1.0, 0.0001],
        )
        self.assertEqual(math.copysign(1.0, saved["exact"][1]), -1.0)

    def test_write_oserror_from_backup_directory_leaves_config_untouched(self) -> None:
        raw = f'{{"token": "{SECRET}", "gateway": {{"port": 18789}}}}'.encode()
        self.config.write_bytes(raw)
        self.backup.mkdir()

        result = self._install()

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("Cannot write OpenClaw config", result.stderr)
        self.assertIn(str(self.config), result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertNotIn("Config written", result.stdout)
        self.assertNotIn(SECRET, result.stdout + result.stderr)
        self.assertEqual(self.config.read_bytes(), raw)
        self.assertTrue(self.backup.is_dir())
        self.assertEqual(set(self.root.iterdir()), {self.config, self.backup})

    def test_extract_error_message_falls_back_on_oversized_int_and_json_errors(self) -> None:
        extract_error_message = runpy.run_path(str(SCRIPT))["extract_error_message"]
        oversized_body = "  " + '{"error": ' + ("9" * 5000) + "}  "
        if hasattr(sys, "set_int_max_str_digits"):
            self.assertEqual(extract_error_message(oversized_body), oversized_body.strip()[:500])
        for exc in (ValueError("digit limit"), RecursionError("maximum recursion depth exceeded")):
            with self.subTest(loads_exc=type(exc).__name__):
                with mock.patch.object(json, "loads", side_effect=exc):
                    self.assertEqual(extract_error_message(oversized_body), oversized_body.strip()[:500])
        raw_body = "  " + '{"status": 502, "detail": "' + ("y" * 600) + '"}  '
        for exc in (TypeError("bad type"), ValueError("bad value"), RecursionError("deep dumps")):
            with self.subTest(dumps_exc=type(exc).__name__):
                with mock.patch.object(json, "dumps", side_effect=exc):
                    self.assertEqual(extract_error_message(raw_body), raw_body.strip()[:500])

    def test_non_positive_concurrency_limits_leave_existing_config_untouched(self) -> None:
        existing = b'{"gateway": {"port": 18789}, "agents": {"defaults": {"maxConcurrent": 4}}}'
        for flag, value in (
            ("--max-concurrent", "0"), ("--max-concurrent", "-1"),
            ("--subagent-max-concurrent", "0"), ("--subagent-max-concurrent", "-4"),
        ):
            for backup in (None, OLD_BACKUP):
                with self.subTest(flag=flag, value=value, backup=backup is not None):
                    self.config.write_bytes(existing)
                    if self.backup.exists():
                        self.backup.unlink()
                    if backup is not None:
                        self.backup.write_bytes(backup)
                    before = {p.name: p.read_bytes() for p in self.root.iterdir()}
                    result = self._install(flag, value)
                    self.assertEqual({p.name: p.read_bytes() for p in self.root.iterdir()}, before)
                    self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertIn(flag, result.stderr)
                    self.assertIn("positive integer", result.stderr)
                    self.assertNotIn("Traceback", result.stderr)
                    self.assertNotIn("Config written", result.stdout)


if __name__ == "__main__":
    unittest.main()
