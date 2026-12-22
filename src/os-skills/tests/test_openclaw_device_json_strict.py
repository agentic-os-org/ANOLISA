#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for strict RFC 8259 JSON handling in OpenClaw device-auth helpers."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import stat
import sys
import tempfile
import unittest
from codecs import BOM_UTF8
from contextlib import redirect_stderr, redirect_stdout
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

OPERATOR_TOKEN = "placeholder-operator-secret-42"


def _load_installer():
    spec = importlib.util.spec_from_file_location("install_openclaw_device_json_strict", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class TestOpenClawDeviceJsonStrict(unittest.TestCase):
    """Reject non-finite numbers, precision-losing floats, and duplicate keys."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.ioc = _load_installer()

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="openclaw-dev-strict-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.args = SimpleNamespace(config=str(self.root / "openclaw.json"))
        self.paired = self.root / "devices" / "paired.json"
        self.device_auth = self.root / "identity" / "device-auth.json"
        self.device_auth_bak = self.device_auth.with_name("device-auth.json.bak")
        self.paired.parent.mkdir(parents=True, exist_ok=True)
        self.device_auth.parent.mkdir(parents=True, exist_ok=True)

    def _reset_backup(self) -> None:
        if self.device_auth_bak.exists():
            self.device_auth_bak.unlink()

    def _assert_device_auth_backed_up_and_removed(
        self, expected_raw: bytes, out: str, err: str
    ) -> None:
        self.assertEqual(err, "")
        self.assertIn("cleared unreadable cached device auth", out)
        self.assertNotIn(OPERATOR_TOKEN, out + err)
        self.assertFalse(self.device_auth.exists())
        self.assertEqual(self.device_auth_bak.read_bytes(), expected_raw)
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(self.device_auth_bak.stat().st_mode), 0o600)
        self.assertEqual(list(self.device_auth.parent.glob("*.tmp")), [])

    def _run_captured(self, fn):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            return fn(), stdout.getvalue(), stderr.getvalue()

    def test_invalid_numbers_rejected_across_all_three_helpers(self) -> None:
        bad_tokens = ("NaN", "Infinity", "-Infinity", "1e400", "-1e400", "1e-400")
        for token in bad_tokens:
            for prefix in (b"", BOM_UTF8):
                with self.subTest(token=token, bom=bool(prefix)):
                    self._reset_backup()
                    paired_raw = prefix + (
                        '{"ro-op":{"role":"operator","scopes":["operator.read"]},'
                        '"rw-op":{"role":"operator","scopes":["operator.write"],"meta":'
                        + token
                        + "}}"
                    ).encode("utf-8")
                    auth_raw = prefix + (
                        '{"tokens":{"operator":{"token":"'
                        + OPERATOR_TOKEN
                        + '","scopes":["operator.write"]},"meta":'
                        + token
                        + "}}"
                    ).encode("utf-8")
                    self.paired.write_bytes(paired_raw)
                    self.device_auth.write_bytes(auth_raw)

                    self.assertFalse(self.ioc.cached_operator_has_write_scope(self.args))

                    paired_res, paired_out, paired_err = self._run_captured(
                        lambda: self.ioc.clear_read_only_operator_pairings(self.args)
                    )
                    self.assertIsNone(paired_res)
                    self.assertEqual((paired_out, paired_err), ("", ""))
                    self.assertEqual(self.paired.read_bytes(), paired_raw)
                    self.assertEqual(list(self.paired.parent.glob("*.tmp")), [])

                    auth_res, auth_out, auth_err = self._run_captured(
                        lambda: self.ioc.clear_cached_operator_device_auth(self.args)
                    )
                    self.assertIsNone(auth_res)
                    self._assert_device_auth_backed_up_and_removed(
                        auth_raw, auth_out, auth_err
                    )

    def test_duplicate_keys_rejected_across_all_three_helpers(self) -> None:
        paired_cases = (
            (
                "duplicate-device-id",
                (
                    '{"ro-op":{"role":"operator","scopes":["operator.read"]},'
                    '"dev-a":{"role":"operator","scopes":["operator.write"]},'
                    '"dev-a":{"role":"operator","scopes":["operator.write"]}}'
                ).encode("utf-8"),
            ),
            (
                "duplicate-nested-field",
                (
                    '{"ro-op":{"role":"operator","scopes":["operator.read"]},'
                    '"rw-op":{"role":"operator","scopes":["operator.read"],"scopes":["operator.write"]}}'
                ).encode("utf-8"),
            ),
            (
                "escaped-duplicate-key",
                (
                    '{"ro-op":{"role":"operator","scopes":["operator.read"]},'
                    '"rw-op":{"role":"operator","scopes":["operator.write"]},'
                    '"rw-\\u006fp":{"role":"operator","scopes":["operator.write"]}}'
                ).encode("utf-8"),
            ),
        )
        for label, raw in paired_cases:
            with self.subTest(target="paired", case=label):
                self.paired.write_bytes(raw)
                res, out, err = self._run_captured(
                    lambda: self.ioc.clear_read_only_operator_pairings(self.args)
                )
                self.assertIsNone(res)
                self.assertEqual((out, err), ("", ""))
                self.assertEqual(self.paired.read_bytes(), raw)
                self.assertEqual(list(self.paired.parent.glob("*.tmp")), [])

        auth_cases = (
            (
                "duplicate-operator-key",
                (
                    '{"tokens":{"operator":{"token":"'
                    + OPERATOR_TOKEN
                    + '","scopes":["operator.read"]},'
                    '"operator":{"token":"'
                    + OPERATOR_TOKEN
                    + '","scopes":["operator.write"]}}}'
                ).encode("utf-8"),
            ),
            (
                "duplicate-tokens-object",
                (
                    '{"tokens":{"operator":{"token":"'
                    + OPERATOR_TOKEN
                    + '","scopes":["operator.read"]}},'
                    '"tokens":{"operator":{"token":"'
                    + OPERATOR_TOKEN
                    + '","scopes":["operator.write"]}}}'
                ).encode("utf-8"),
            ),
            (
                "escaped-duplicate-operator",
                (
                    '{"tokens":{"operator":{"token":"'
                    + OPERATOR_TOKEN
                    + '","scopes":["operator.read"]},'
                    '"o\\u0070erator":{"token":"'
                    + OPERATOR_TOKEN
                    + '","scopes":["operator.write"]}}}'
                ).encode("utf-8"),
            ),
        )
        for label, raw in auth_cases:
            with self.subTest(target="device-auth", case=label):
                self._reset_backup()
                self.device_auth.write_bytes(raw)
                self.assertFalse(self.ioc.cached_operator_has_write_scope(self.args))
                res, out, err = self._run_captured(
                    lambda: self.ioc.clear_cached_operator_device_auth(self.args)
                )
                self.assertIsNone(res)
                self._assert_device_auth_backed_up_and_removed(raw, out, err)

    def test_write_private_json_defaults_to_rejecting_nonfinite_numbers(self) -> None:
        target = self.root / "out.json"
        for value in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    self.ioc.write_private_json(target, {"bad": value})
                self.assertFalse(target.exists())
                self.assertEqual(list(self.root.glob("*.tmp")), [])

    def test_helpers_reject_nonfinite_values_during_serialization(self) -> None:
        paired_raw = b'{"ro-op":{"role":"operator","scopes":["operator.read"]},"rw-op":{"role":"operator","scopes":["operator.write"]}}'
        auth_raw = (
            '{"tokens":{"operator":{"token":"'
            + OPERATOR_TOKEN
            + '","scopes":["operator.read"]},"device":{"scopes":["device.read"]}}}'
        ).encode("utf-8")
        self.paired.write_bytes(paired_raw)
        self.device_auth.write_bytes(auth_raw)

        with mock.patch.object(
            self.ioc.json,
            "loads",
            return_value={
                "ro-op": {"role": "operator", "scopes": ["operator.read"]},
                "rw-op": {"role": "operator", "scopes": ["operator.write"], "x": float("inf")},
            },
        ):
            res, out, err = self._run_captured(
                lambda: self.ioc.clear_read_only_operator_pairings(self.args)
            )
        self.assertIsNone(res)
        self.assertEqual(out, "")
        self.assertIn("unserializable JSON value", err)
        self.assertEqual(self.paired.read_bytes(), paired_raw)
        self.assertEqual(list(self.paired.parent.glob("*.tmp")), [])

        with mock.patch.object(
            self.ioc.json,
            "loads",
            return_value={
                "tokens": {
                    "operator": {"token": OPERATOR_TOKEN, "scopes": ["operator.read"]},
                    "device": {"scopes": ["device.read"], "x": float("nan")},
                }
            },
        ):
            res, out, err = self._run_captured(
                lambda: self.ioc.clear_cached_operator_device_auth(self.args)
            )
        self.assertIsNone(res)
        self._assert_device_auth_backed_up_and_removed(auth_raw, out, err)

    def test_valid_utf8_and_bom_finite_json_still_works(self) -> None:
        for prefix in (b"", BOM_UTF8):
            with self.subTest(bom=bool(prefix)):
                self._reset_backup()
                paired_data = {
                    "ro-op": {"role": "operator", "scopes": ["operator.read"]},
                    "rw-op": {
                        "role": "operator",
                        "scopes": ["operator.write"],
                        "ratio": 0.1,
                        "small": 5e-324,
                        "big": 1e308,
                        "negZero": -0.0,
                        "text": "NaN",
                    },
                }
                auth_data = {
                    "tokens": {
                        "operator": {"token": OPERATOR_TOKEN, "scopes": ["operator.write"]},
                        "device": {"scopes": ["device.read"], "ratio": 0.25},
                    }
                }
                self.paired.write_bytes(prefix + json.dumps(paired_data).encode("utf-8"))
                self.device_auth.write_bytes(prefix + json.dumps(auth_data).encode("utf-8"))

                self.assertTrue(self.ioc.cached_operator_has_write_scope(self.args))

                _, out, err = self._run_captured(
                    lambda: self.ioc.clear_read_only_operator_pairings(self.args)
                )
                self.assertEqual(err, "")
                self.assertIn("cleared read-only operator pairing", out)
                updated_paired = json.loads(self.paired.read_text(encoding="utf-8"))
                self.assertEqual(updated_paired, {"rw-op": paired_data["rw-op"]})
                self.assertEqual(repr(updated_paired["rw-op"]["negZero"]), "-0.0")

                _, out, err = self._run_captured(
                    lambda: self.ioc.clear_cached_operator_device_auth(self.args)
                )
                self.assertEqual(err, "")
                self.assertIn("cleared cached operator device auth", out)
                self.assertFalse(self.device_auth_bak.exists())
                updated_auth = json.loads(self.device_auth.read_text(encoding="utf-8"))
                self.assertEqual(updated_auth, {"tokens": {"device": auth_data["tokens"]["device"]}})


if __name__ == "__main__":
    unittest.main()
