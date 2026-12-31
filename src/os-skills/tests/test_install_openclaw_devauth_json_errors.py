#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for JSON parse/serialize error handling in OpenClaw device-auth and pairing helpers."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "ai" / "install-openclaw" / "scripts" / "install_openclaw.py"


def _load_installer():
    spec = importlib.util.spec_from_file_location("install_openclaw_devauth_json_errors", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class TestOpenClawDeviceAuthJsonErrors(unittest.TestCase):
    """Verify lone surrogates, oversized JSON ints, and deep nesting never crash operator recovery."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.ioc = _load_installer()

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="openclaw-devauth-json-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.args = SimpleNamespace(config=str(self.root / "openclaw.json"), dry_run=False, skip_gateway_write_check=False, gateway_write_check_timeout=5)
        self.paired = self.root / "devices" / "paired.json"
        self.device_auth = self.root / "identity" / "device-auth.json"
        self.device_auth_bak = self.device_auth.with_name("device-auth.json.bak")
        self.paired.parent.mkdir(parents=True, exist_ok=True)
        self.device_auth.parent.mkdir(parents=True, exist_ok=True)

    def _run_captured(self, fn):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            return fn(), stdout.getvalue(), stderr.getvalue()

    def _assert_device_auth_healed(self, expected_raw: bytes, result, out: str, err: str) -> None:
        self.assertIsNone(result)
        self.assertEqual(err, "")
        self.assertIn("cleared unreadable cached device auth", out)
        self.assertFalse(self.device_auth.exists())
        self.assertEqual(self.device_auth_bak.read_bytes(), expected_raw)
        self.assertEqual(list(self.device_auth.parent.glob("*.tmp")), [])

    def test_lone_surrogate_in_device_auth_backs_up_and_removes_without_token_leak(self) -> None:
        secret_token = "placeholder-operator-secret-value-991"
        payloads = (
            ("surrogate-in-sibling-value", ('{"tokens":{"operator":{"token":"' + secret_token + '","scopes":["operator.read"]},"other":"\\ud800"}}').encode("ascii")),
            ("surrogate-in-sibling-key", ('{"tokens":{"operator":{"token":"' + secret_token + '","scopes":["operator.read"]},"bad\\udfffkey":{"scopes":["device.read"]}}}').encode("ascii")),
        )
        for label, raw in payloads:
            with self.subTest(case=label):
                if self.device_auth_bak.exists():
                    self.device_auth_bak.unlink()
                self.device_auth.write_bytes(raw)
                result, out, err = self._run_captured(lambda: self.ioc.clear_cached_operator_device_auth(self.args))
                self._assert_device_auth_healed(raw, result, out, err)
                self.assertNotIn(secret_token, out + err)
                if os.name == "posix":
                    self.assertEqual(stat.S_IMODE(self.device_auth_bak.stat().st_mode), 0o600)

    def test_lone_surrogate_in_paired_json_warns_preserves_original_and_leaks_nothing(self) -> None:
        retained_token = "placeholder-retained-pairing-secret-882"
        raw = (
            '{"ro-op":{"role":"operator","scopes":["operator.read"]},'
            '"rw-op":{"role":"operator","scopes":["operator.write"],"token":"' + retained_token + '","note":"\\ud800"}}'
        ).encode("ascii")
        self.paired.write_bytes(raw)
        result, out, err = self._run_captured(lambda: self.ioc.clear_read_only_operator_pairings(self.args))
        self.assertIsNone(result)
        self.assertEqual(out, "")
        for expected in ("Warning:", str(self.paired), "unpaired Unicode surrogate"):
            self.assertIn(expected, err)
        self.assertNotIn(retained_token, out + err)
        self.assertEqual(self.paired.read_bytes(), raw)
        self.assertEqual(list(self.paired.parent.glob("*.tmp")), [])

    def test_oversized_integer_in_device_auth_and_paired_json_degrades_and_heals(self) -> None:
        huge = "9" * 5000
        paired_raw = ('{"ro-op":{"role":"operator","scopes":["operator.read"]},"big":' + huge + "}").encode("ascii")
        auth_raw = ('{"tokens":{"operator":{"scopes":["operator.write"]}},"big":' + huge + "}").encode("ascii")
        self.paired.write_bytes(paired_raw)
        self.device_auth.write_bytes(auth_raw)
        if hasattr(sys, "set_int_max_str_digits"):
            ctx = mock.patch.object(self.ioc.json, "loads", wraps=json.loads)
        else:
            # Python 3.9.6 without the CVE-2020-10735 backport does not enforce 4300-digit integer limits.
            ctx = mock.patch.object(self.ioc.json, "loads", side_effect=ValueError("Exceeds the limit (4300 digits) for integer string conversion"))
        with ctx:
            self._assert_parse_error_degrades_and_heals(paired_raw, auth_raw)

    def _assert_parse_error_degrades_and_heals(self, paired_raw: bytes, auth_raw: bytes) -> None:
        self.assertFalse(self.ioc.cached_operator_has_write_scope(self.args))
        paired_res, paired_out, paired_err = self._run_captured(lambda: self.ioc.clear_read_only_operator_pairings(self.args))
        auth_res, auth_out, auth_err = self._run_captured(lambda: self.ioc.clear_cached_operator_device_auth(self.args))
        self.assertIsNone(paired_res)
        self.assertEqual((paired_out, paired_err), ("", ""))
        self.assertEqual(self.paired.read_bytes(), paired_raw)
        self._assert_device_auth_healed(auth_raw, auth_res, auth_out, auth_err)

    def test_deeply_nested_json_handles_recursion_error_across_all_three_helpers(self) -> None:
        deep_raw = b'{"a":{"b":{}}}'
        self.paired.write_bytes(deep_raw)
        self.device_auth.write_bytes(deep_raw)
        with mock.patch.object(
            self.ioc.json,
            "loads",
            side_effect=RecursionError("maximum recursion depth exceeded"),
        ):
            self._assert_parse_error_degrades_and_heals(deep_raw, deep_raw)

    def test_write_serialization_value_and_recursion_errors_recover_cleanly(self) -> None:
        paired_raw = json.dumps({"ro-op": {"role": "operator", "scopes": ["operator.read"]}, "rw-op": {"role": "operator", "scopes": ["operator.write"]}}).encode("utf-8")
        auth_raw = json.dumps({"tokens": {"operator": {"token": "placeholder-op-val", "scopes": ["operator.read"]}, "device": {"token": "placeholder-dev-val", "scopes": ["device.read"]}}}).encode("utf-8")
        for exc, expected_detail in (
            (ValueError("Circular reference detected"), "unserializable JSON value"),
            (RecursionError("maximum recursion depth exceeded"), "maximum recursion depth exceeded"),
        ):
            with self.subTest(error=type(exc).__name__):
                if self.device_auth_bak.exists():
                    self.device_auth_bak.unlink()
                self.paired.write_bytes(paired_raw)
                self.device_auth.write_bytes(auth_raw)
                with mock.patch.object(self.ioc, "write_private_json", side_effect=exc):
                    p_res, p_out, p_err = self._run_captured(lambda: self.ioc.clear_read_only_operator_pairings(self.args))
                    a_res, a_out, a_err = self._run_captured(lambda: self.ioc.clear_cached_operator_device_auth(self.args))
                self.assertIsNone(p_res)
                self.assertEqual(p_out, "")
                self.assertIn(expected_detail, p_err)
                self.assertEqual(self.paired.read_bytes(), paired_raw)
                self._assert_device_auth_healed(auth_raw, a_res, a_out, a_err)

    def test_ensure_gateway_write_scope_survives_surrogate_caches_and_preserves_valid_control(self) -> None:
        paired_bad = ('{"ro-op":{"role":"operator","scopes":["operator.read"]},"rw-op":{"role":"operator","scopes":["operator.write"],"note":"\\ud800"}}').encode("ascii")
        auth_bad = ('{"tokens":{"operator":{"scopes":["operator.read"]},"other":"\\ud800"}}').encode("ascii")
        self.paired.write_bytes(paired_bad)
        self.device_auth.write_bytes(auth_bad)
        smoke_ok = subprocess.CompletedProcess([], 0, stdout="ok", stderr="")
        with mock.patch.object(self.ioc, "run_gateway_write_smoke", return_value=smoke_ok) as smoke_mock:
            _, out, err = self._run_captured(lambda: self.ioc.ensure_gateway_write_scope(self.args))
        self.assertEqual(smoke_mock.call_count, 1)
        self.assertIn("Gateway write-scope smoke test passed.", out)
        self.assertIn("unpaired Unicode surrogate", err)
        self.assertFalse(self.device_auth.exists())
        self.assertEqual(self.device_auth_bak.read_bytes(), auth_bad)
        # Control: valid UTF-8 caches (including astral emoji/CJK) still prune only read-only operator entries.
        self.paired.write_text(json.dumps({"ro-op": {"role": "operator", "scopes": ["operator.read"]}, "rw-op": {"role": "operator", "scopes": ["operator.write"], "label": "网关🚀"}}, ensure_ascii=False), encoding="utf-8")
        self.device_auth.write_text(json.dumps({"tokens": {"operator": {"scopes": ["operator.read"]}, "device": {"scopes": ["device.read"], "label": "设备✅"}}}, ensure_ascii=False), encoding="utf-8")
        self._run_captured(lambda: self.ioc.clear_read_only_operator_pairings(self.args))
        self._run_captured(lambda: self.ioc.clear_cached_operator_device_auth(self.args))
        self.assertEqual(list(json.loads(self.paired.read_text(encoding="utf-8")).keys()), ["rw-op"])
        self.assertEqual(json.loads(self.device_auth.read_text(encoding="utf-8")), {"tokens": {"device": {"scopes": ["device.read"], "label": "设备✅"}}})


if __name__ == "__main__":
    unittest.main()
