#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for write/unlink OSError handling in OpenClaw device auth and pairing helpers."""

import errno
import importlib.util
import io
import json
import os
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
    spec = importlib.util.spec_from_file_location("install_openclaw_device_auth_oserror", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class TestOpenClawDeviceAuthWriteOSError(unittest.TestCase):
    """Verify write and unlink OSErrors in device auth and pairing cleanup warn and return cleanly."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.ioc = _load_installer()

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="openclaw-dev-oserror-")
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

    def _assert_warned_unchanged(self, target: Path, raw: bytes, result, out: str, err: str, detail: str = "") -> None:
        self.assertIsNone(result)
        self.assertEqual(out, "")
        for token in ("Warning:", str(target)) + ((detail,) if detail else ()):
            self.assertIn(token, err)
        self.assertEqual(target.read_bytes(), raw)
        self.assertEqual(list(target.parent.glob("*.tmp")), [])

    def test_clear_read_only_operator_pairings_and_tokens_rewrite_warn_on_write_oserror(self) -> None:
        paired_raw = json.dumps({"ro-op": {"role": "operator", "scopes": ["operator.read"]}, "rw-op": {"role": "operator", "scopes": ["operator.write"]}}).encode("utf-8")
        self.paired.write_bytes(paired_raw)
        for exc in (PermissionError(errno.EACCES, "Permission denied"), OSError(errno.EROFS, "Read-only file system"), OSError(errno.ENOSPC, "No space left on device")):
            with self.subTest(target="paired", errno=exc.errno), mock.patch.object(self.ioc, "write_private_json", side_effect=exc):
                result, out, err = self._run_captured(lambda: self.ioc.clear_read_only_operator_pairings(self.args))
                self._assert_warned_unchanged(self.paired, paired_raw, result, out, err, exc.strerror)

        auth_raw = json.dumps({"tokens": {"operator": {"token": "placeholder-op-token", "scopes": ["operator.read"]}, "device": {"token": "placeholder-dev-token", "scopes": ["device.read"]}}}).encode("utf-8")
        self.device_auth.write_bytes(auth_raw)
        exc = PermissionError(errno.EACCES, "Permission denied")
        with mock.patch.object(self.ioc, "write_private_json", side_effect=exc):
            result, out, err = self._run_captured(lambda: self.ioc.clear_cached_operator_device_auth(self.args))
        self._assert_warned_unchanged(self.device_auth, auth_raw, result, out, err, "Permission denied")

    def test_unreadable_backup_failure_preserves_original_cache_without_unlinking(self) -> None:
        for label, raw in (("invalid-json", b"NOT JSON {{{"), ("invalid-utf8", b'{"tokens": "\xff"}'), ("non-object-json", b'["unexpected", "list"]')):
            with self.subTest(case=label):
                self.device_auth.write_bytes(raw)
                # A directory at device-auth.json.bak triggers a real OS replace error even under root.
                self.device_auth_bak.mkdir(exist_ok=True)
                with mock.patch.object(Path, "unlink", wraps=Path.unlink) as unlink_spy:
                    result, out, err = self._run_captured(lambda: self.ioc.clear_cached_operator_device_auth(self.args))
                self.assertEqual(unlink_spy.call_count, 0, "must not unlink when backup write fails")
                self._assert_warned_unchanged(self.device_auth, raw, result, out, err)
                self.assertTrue(self.device_auth_bak.is_dir())
                self.device_auth_bak.rmdir()

    def test_clear_cached_device_auth_unlink_missing_ok_and_permission_error(self) -> None:
        top_level_op = json.dumps({"role": "operator", "scopes": ["operator.read"]}).encode("utf-8")
        with self.subTest(case="concurrent-delete-unreadable-branch"):
            raw = b"CORRUPT {{{"
            self.device_auth.write_bytes(raw)
            real_write_bytes = self.ioc.write_private_bytes
            with mock.patch.object(self.ioc, "write_private_bytes", side_effect=lambda p, b: (real_write_bytes(p, b), self.device_auth.unlink())):
                result, out, err = self._run_captured(lambda: self.ioc.clear_cached_operator_device_auth(self.args))
            self.assertIsNone(result)
            self.assertEqual(err, "")
            self.assertIn("cleared unreadable cached device auth", out)
            self.assertEqual(self.device_auth_bak.read_bytes(), raw)

        with self.subTest(case="concurrent-delete-role-operator-branch"):
            self.device_auth.write_bytes(top_level_op)
            real_read_bytes = Path.read_bytes
            with mock.patch.object(Path, "read_bytes", autospec=True, side_effect=lambda p: (real_read_bytes(p), p.unlink() if p == self.device_auth else None)[0]):
                result, out, err = self._run_captured(lambda: self.ioc.clear_cached_operator_device_auth(self.args))
            self.assertIsNone(result)
            self.assertEqual(err, "")
            self.assertIn("cleared cached operator device auth", out)

        for label, payload, expect_bak in (("unlink-eperm-role-operator", top_level_op, False), ("unlink-eperm-after-backup", b"BROKEN JSON", True)):
            with self.subTest(case=label):
                self.device_auth.write_bytes(payload)
                exc = PermissionError(errno.EACCES, "Permission denied")
                with mock.patch.object(Path, "unlink", side_effect=exc):
                    result, out, err = self._run_captured(lambda: self.ioc.clear_cached_operator_device_auth(self.args))
                self._assert_warned_unchanged(self.device_auth, payload, result, out, err, "Permission denied")
                if expect_bak:
                    self.assertEqual(self.device_auth_bak.read_bytes(), payload)

    @unittest.skipUnless(os.name == "posix" and os.geteuid() != 0, "Non-root POSIX required for 0500 denial")
    def test_readonly_0500_directories_warn_and_proceed_to_smoke_test(self) -> None:
        paired_raw = json.dumps({"ro-op": {"role": "operator", "scopes": ["operator.read"]}}).encode("utf-8")
        for label, auth_raw in (
            ("tokens-operator", json.dumps({"tokens": {"operator": {"scopes": ["operator.read"]}}}).encode("utf-8")),
            ("role-operator", json.dumps({"role": "operator", "scopes": ["operator.read"]}).encode("utf-8")),
            ("corrupt-json", b"CORRUPT {{{"),
        ):
            with self.subTest(case=label):
                self.paired.write_bytes(paired_raw)
                self.device_auth.write_bytes(auth_raw)
                os.chmod(self.paired.parent, 0o500)
                os.chmod(self.device_auth.parent, 0o500)
                try:
                    smoke_ok = subprocess.CompletedProcess([], 0, stdout="ok", stderr="")
                    with mock.patch.object(self.ioc, "run_gateway_write_smoke", return_value=smoke_ok) as smoke_mock:
                        _, _, err = self._run_captured(lambda: self.ioc.ensure_gateway_write_scope(self.args))
                    self.assertEqual(smoke_mock.call_count, 1)
                    for expected in ("Warning:", str(self.device_auth), str(self.paired)):
                        self.assertIn(expected, err)
                finally:
                    os.chmod(self.paired.parent, 0o700)
                    os.chmod(self.device_auth.parent, 0o700)
                self.assertEqual(self.paired.read_bytes(), paired_raw)
                self.assertEqual(self.device_auth.read_bytes(), auth_raw)
                self.assertFalse(self.device_auth_bak.exists())

    def test_surrogate_write_backup_failure_preserves_original_device_auth(self) -> None:
        raw = (
            '{"tokens":{"operator":{"token":"placeholder-op-token","scopes":["operator.read"]},'
            '"other":"\\ud800"}}'
        ).encode("ascii")
        self.device_auth.write_bytes(raw)
        # A directory at device-auth.json.bak triggers a real OS replace error during surrogate fallback.
        self.device_auth_bak.mkdir(exist_ok=True)
        try:
            with mock.patch.object(Path, "unlink", wraps=Path.unlink) as unlink_spy:
                result, out, err = self._run_captured(
                    lambda: self.ioc.clear_cached_operator_device_auth(self.args)
                )
            self.assertEqual(unlink_spy.call_count, 0, "must not unlink when surrogate fallback backup fails")
            self._assert_warned_unchanged(self.device_auth, raw, result, out, err)
        finally:
            self.device_auth_bak.rmdir()


if __name__ == "__main__":
    unittest.main()
