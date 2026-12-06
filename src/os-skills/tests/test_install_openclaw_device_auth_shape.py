#!/usr/bin/env python3
"""Regression tests for non-object OpenClaw device-auth.json caches (#5555)."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace

sys.dont_write_bytecode = True

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "install-openclaw"
    / "scripts"
    / "install_openclaw.py"
)


def _load_installer():
    spec = importlib.util.spec_from_file_location("install_openclaw_dev_auth_shape", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class TestNonObjectDeviceAuthCache(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.ioc = _load_installer()

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="openclaw-devauth-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.device_auth = self.root / "identity" / "device-auth.json"
        self.backup = self.device_auth.with_name("device-auth.json.bak")
        self.device_auth.parent.mkdir(parents=True)
        self.args = SimpleNamespace(config=str(self.root / "openclaw.json"))

    def test_non_object_roots_return_false_and_recover_with_private_backup(self) -> None:
        for raw in (b"null", b"[]", b'"token"', b"true", b"42"):
            with self.subTest(raw=raw):
                if self.backup.exists():
                    self.backup.unlink()
                self.device_auth.write_bytes(raw)
                self.assertFalse(self.ioc.cached_operator_has_write_scope(self.args))
                with redirect_stdout(io.StringIO()):
                    self.ioc.clear_cached_operator_device_auth(self.args)
                self.assertFalse(self.device_auth.exists())
                self.assertTrue(self.backup.exists())
                self.assertEqual(self.backup.read_bytes(), raw)
                if os.name == "posix":
                    self.assertEqual(stat.S_IMODE(self.backup.stat().st_mode), 0o600)

    def test_failed_backup_leaves_original_non_object_cache_intact(self) -> None:
        self.device_auth.write_bytes(b"[]")
        # Occupying the backup path with a directory forces backup write to fail.
        self.backup.mkdir()
        with self.assertRaises(OSError):
            with redirect_stdout(io.StringIO()):
                self.ioc.clear_cached_operator_device_auth(self.args)
        self.assertTrue(self.device_auth.exists())
        self.assertEqual(self.device_auth.read_bytes(), b"[]")

    def test_valid_object_write_scope_and_selective_reset_preserved(self) -> None:
        payload = {
            "version": 1,
            "tokens": {
                "operator": {"token": "op", "scopes": ["operator.write"]},
                "node": {"token": "nd", "scopes": ["node.read"]},
            },
        }
        self.device_auth.write_text(json.dumps(payload), encoding="utf-8")
        self.assertTrue(self.ioc.cached_operator_has_write_scope(self.args))
        with redirect_stdout(io.StringIO()):
            self.ioc.clear_cached_operator_device_auth(self.args)
        remaining = json.loads(self.device_auth.read_text(encoding="utf-8"))
        self.assertEqual(remaining["version"], 1)
        self.assertNotIn("operator", remaining["tokens"])
        self.assertEqual(remaining["tokens"]["node"]["token"], "nd")

    def test_absent_cache_is_safe(self) -> None:
        self.assertFalse(self.ioc.cached_operator_has_write_scope(self.args))
        self.ioc.clear_cached_operator_device_auth(self.args)


if __name__ == "__main__":
    unittest.main()
