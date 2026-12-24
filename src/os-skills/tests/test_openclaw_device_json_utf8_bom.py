#!/usr/bin/env python3
"""Regression tests for UTF-8 BOM handling in OpenClaw device/pairing JSON."""

from __future__ import annotations

import importlib.util
import io
import json
import sys
import tempfile
import unittest
from codecs import BOM_UTF8
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.dont_write_bytecode = True

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "install-openclaw"
    / "scripts"
    / "install_openclaw.py"
)


def _load_installer():
    spec = importlib.util.spec_from_file_location("install_openclaw_device_bom", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class TestOpenClawDeviceJsonUtf8Bom(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.ioc = _load_installer()

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="openclaw-dev-bom-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.args = SimpleNamespace(config=str(self.root / "openclaw.json"))
        self.paired = self.root / "devices" / "paired.json"
        self.device_auth = self.root / "identity" / "device-auth.json"
        self.device_auth_bak = self.device_auth.with_name("device-auth.json.bak")
        self.paired.parent.mkdir(parents=True, exist_ok=True)
        self.device_auth.parent.mkdir(parents=True, exist_ok=True)

    def test_clear_read_only_operator_pairings_reads_utf8_bom(self) -> None:
        data = {
            "ro-op": {"role": "operator", "scopes": ["operator.read"]},
            "rw-op": {"role": "operator", "scopes": ["operator.write"]},
            "node-dev": {"role": "node", "scopes": ["node.read"]},
        }
        self.paired.write_bytes(BOM_UTF8 + json.dumps(data).encode("utf-8"))

        with redirect_stdout(io.StringIO()):
            self.ioc.clear_read_only_operator_pairings(self.args)

        updated = json.loads(self.paired.read_text(encoding="utf-8"))
        self.assertEqual(sorted(updated.keys()), ["node-dev", "rw-op"])

    def test_cached_operator_has_write_scope_reads_utf8_bom(self) -> None:
        write_auth = {"tokens": {"operator": {"scopes": ["operator.write"]}}}
        self.device_auth.write_bytes(BOM_UTF8 + json.dumps(write_auth).encode("utf-8"))
        self.assertTrue(self.ioc.cached_operator_has_write_scope(self.args))

        read_auth = {"tokens": {"operator": {"scopes": ["operator.read"]}}}
        self.device_auth.write_bytes(BOM_UTF8 + json.dumps(read_auth).encode("utf-8"))
        self.assertFalse(self.ioc.cached_operator_has_write_scope(self.args))

    def test_clear_cached_operator_device_auth_preserves_valid_bom_non_operator(self) -> None:
        raw = BOM_UTF8 + json.dumps({"tokens": {"device": {"scopes": ["read"]}}}).encode("utf-8")
        self.device_auth.write_bytes(raw)

        with redirect_stdout(io.StringIO()):
            self.ioc.clear_cached_operator_device_auth(self.args)

        self.assertTrue(self.device_auth.exists())
        self.assertEqual(self.device_auth.read_bytes(), raw)
        self.assertFalse(self.device_auth_bak.exists())

    def test_clear_cached_operator_device_auth_clears_only_operator_with_bom(self) -> None:
        payload = {
            "tokens": {
                "operator": {"scopes": ["operator.read"]},
                "device": {"scopes": ["read"]},
            }
        }
        self.device_auth.write_bytes(BOM_UTF8 + json.dumps(payload).encode("utf-8"))

        with redirect_stdout(io.StringIO()):
            self.ioc.clear_cached_operator_device_auth(self.args)

        self.assertTrue(self.device_auth.exists())
        self.assertFalse(self.device_auth_bak.exists())
        updated = json.loads(self.device_auth.read_text(encoding="utf-8"))
        self.assertEqual(updated, {"tokens": {"device": {"scopes": ["read"]}}})

    def test_invalid_bom_device_auth_still_backs_up_and_unlinks(self) -> None:
        for raw in (BOM_UTF8 + b"{", BOM_UTF8 + BOM_UTF8 + b"{}"):
            with self.subTest(raw=raw):
                if self.device_auth_bak.exists():
                    self.device_auth_bak.unlink()
                self.device_auth.write_bytes(raw)
                with redirect_stdout(io.StringIO()):
                    self.ioc.clear_cached_operator_device_auth(self.args)
                self.assertFalse(self.device_auth.exists())
                self.assertEqual(self.device_auth_bak.read_bytes(), raw)

    def test_non_object_device_auth_does_not_crash_and_backs_up(self) -> None:
        for raw in (b"[]", b'"text"', b"null", b"42"):
            with self.subTest(raw=raw):
                if self.device_auth_bak.exists():
                    self.device_auth_bak.unlink()
                self.device_auth.write_bytes(raw)
                self.assertFalse(self.ioc.cached_operator_has_write_scope(self.args))
                with redirect_stdout(io.StringIO()):
                    self.ioc.clear_cached_operator_device_auth(self.args)
                self.assertFalse(self.device_auth.exists())
                self.assertEqual(self.device_auth_bak.read_bytes(), raw)

    def test_bom_helpers_skip_exists_and_handle_permission_error(self) -> None:
        paired_raw = BOM_UTF8 + b'{"ro-op":{"role":"operator","scopes":["operator.read"]}}'
        auth_raw = BOM_UTF8 + b'{"tokens":{"operator":{"scopes":["operator.write"]}}}'
        self.paired.write_bytes(paired_raw)
        self.device_auth.write_bytes(auth_raw)
        no_stat = mock.patch.object(Path, "exists", side_effect=AssertionError("exists() called"))
        with no_stat, redirect_stdout(io.StringIO()):
            self.assertTrue(self.ioc.cached_operator_has_write_scope(self.args))
            self.ioc.clear_read_only_operator_pairings(self.args)
            self.ioc.clear_cached_operator_device_auth(self.args)
        self.assertEqual(json.loads(self.paired.read_text(encoding="utf-8")), {})
        self.assertEqual(json.loads(self.device_auth.read_text(encoding="utf-8")), {"tokens": {}})

        err = PermissionError(13, "Permission denied")
        self.paired.write_bytes(paired_raw)
        self.device_auth.write_bytes(auth_raw)
        with mock.patch.object(Path, "exists", side_effect=err), mock.patch.object(
            Path, "read_text", side_effect=err
        ), mock.patch.object(Path, "read_bytes", side_effect=err):
            self.assertIsNone(self.ioc.clear_read_only_operator_pairings(self.args))
            self.assertFalse(self.ioc.cached_operator_has_write_scope(self.args))
            self.assertIsNone(self.ioc.clear_cached_operator_device_auth(self.args))
        self.assertEqual(self.paired.read_bytes(), paired_raw)
        self.assertEqual(self.device_auth.read_bytes(), auth_raw)
        self.assertFalse(self.device_auth_bak.exists())


if __name__ == "__main__":
    unittest.main()
