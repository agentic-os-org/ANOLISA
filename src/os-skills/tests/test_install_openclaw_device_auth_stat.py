#!/usr/bin/env python3
"""Regression tests avoiding pre-try Path.exists() in OpenClaw device auth helpers."""

from __future__ import annotations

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

SCRIPT = (
    Path(__file__).resolve().parents[1] / "ai" / "install-openclaw" / "scripts" / "install_openclaw.py"
)


def _load_installer():
    spec = importlib.util.spec_from_file_location("install_openclaw_device_auth_stat", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class TestOpenClawDeviceAuthNoPreTryStat(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.ioc = _load_installer()

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="openclaw-dev-stat-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.args = SimpleNamespace(
            config=str(self.root / "openclaw.json"),
            dry_run=False,
            skip_gateway_write_check=False,
            gateway_write_check_timeout=5,
        )
        self.paired = self.root / "devices" / "paired.json"
        self.device_auth = self.root / "identity" / "device-auth.json"
        self.device_auth_bak = self.device_auth.with_name("device-auth.json.bak")
        self.paired.parent.mkdir(parents=True, exist_ok=True)
        self.device_auth.parent.mkdir(parents=True, exist_ok=True)

    def _forbid_exists(self):
        return mock.patch.object(
            Path, "exists", side_effect=AssertionError("pre-try exists() stat must not run")
        )

    def _assert_all_fall_back(self) -> None:
        self.assertIsNone(self.ioc.clear_read_only_operator_pairings(self.args))
        self.assertFalse(self.ioc.cached_operator_has_write_scope(self.args))
        self.assertIsNone(self.ioc.clear_cached_operator_device_auth(self.args))

    def test_helpers_do_not_call_exists_when_reading_valid_files(self) -> None:
        paired = {
            "ro-op": {"role": "operator", "scopes": ["operator.read"]},
            "rw-op": {"role": "operator", "scopes": ["operator.write"]},
            "node-dev": {"role": "node", "scopes": ["node.read"]},
        }
        self.paired.write_text(json.dumps(paired), encoding="utf-8")
        self.device_auth.write_text(
            json.dumps({"tokens": {"operator": {"scopes": ["operator.write"]}}}), encoding="utf-8"
        )
        mixed = {"tokens": {"operator": {"scopes": ["operator.read"]}, "device": {"scopes": ["read"]}}}
        with self._forbid_exists(), redirect_stdout(io.StringIO()):
            self.ioc.clear_read_only_operator_pairings(self.args)
            self.assertTrue(self.ioc.cached_operator_has_write_scope(self.args))
            self.device_auth.write_text(json.dumps(mixed), encoding="utf-8")
            self.assertFalse(self.ioc.cached_operator_has_write_scope(self.args))
            self.ioc.clear_cached_operator_device_auth(self.args)
        self.assertEqual(sorted(json.loads(self.paired.read_text(encoding="utf-8"))), ["node-dev", "rw-op"])
        self.assertEqual(
            json.loads(self.device_auth.read_text(encoding="utf-8")), {"tokens": {"device": {"scopes": ["read"]}}}
        )

    def test_helpers_handle_permission_and_os_errors_without_stat(self) -> None:
        paired_raw = b'{"ro-op":{"role":"operator","scopes":["operator.read"]}}'
        auth_raw = b'{"tokens":{"operator":{"scopes":["operator.write"]}}}'
        self.paired.write_bytes(paired_raw)
        self.device_auth.write_bytes(auth_raw)
        errors = (
            PermissionError(errno.EACCES, "Permission denied"),
            OSError(errno.ENOTDIR, "Not a directory"),
            OSError(errno.ELOOP, "Too many levels of symbolic links"),
            OSError(errno.EIO, "Input/output error"),
        )
        for exc in errors:
            with self.subTest(errno=exc.errno):
                with mock.patch.object(Path, "exists", side_effect=exc), mock.patch.object(
                    Path, "read_text", side_effect=exc
                ), mock.patch.object(Path, "read_bytes", side_effect=exc):
                    self._assert_all_fall_back()
                self.assertEqual(self.paired.read_bytes(), paired_raw)
                self.assertEqual(self.device_auth.read_bytes(), auth_raw)
                self.assertFalse(self.device_auth_bak.exists())

    def test_missing_broken_symlink_and_directory_paths_fall_back(self) -> None:
        with self._forbid_exists():
            self._assert_all_fall_back()
            self.paired.symlink_to(self.root / "missing-paired.json")
            self.device_auth.symlink_to(self.root / "missing-device-auth.json")
            self._assert_all_fall_back()
            self.paired.unlink()
            self.device_auth.unlink()
            self.paired.mkdir()
            self.device_auth.mkdir()
            self._assert_all_fall_back()
        self.assertTrue(self.paired.is_dir())
        self.assertTrue(self.device_auth.is_dir())
        self.assertFalse(self.device_auth_bak.exists())

    def test_toctou_file_not_found_and_corrupt_backup_skip_exists(self) -> None:
        self.paired.write_text("{}", encoding="utf-8")
        self.device_auth.write_bytes(b"NOT JSON {{{")
        vanished = FileNotFoundError(errno.ENOENT, "vanished")
        with self._forbid_exists(), mock.patch.object(
            Path, "read_text", side_effect=vanished
        ), mock.patch.object(Path, "read_bytes", side_effect=vanished):
            self._assert_all_fall_back()
        self.assertFalse(self.device_auth_bak.exists())

        with self._forbid_exists(), redirect_stdout(io.StringIO()):
            self.ioc.clear_cached_operator_device_auth(self.args)
        self.assertFalse(self.device_auth.exists())
        self.assertEqual(self.device_auth_bak.read_bytes(), b"NOT JSON {{{")

    @unittest.skipUnless(os.name == "posix" and os.geteuid() != 0, "Non-root POSIX required for 0400 denial")
    def test_unsearchable_parent_directories_fall_back_on_posix(self) -> None:
        paired_raw = b'{"ro-op":{"role":"operator","scopes":["operator.read"]}}'
        auth_raw = b'{"tokens":{"operator":{"scopes":["operator.write"]}}}'
        self.paired.write_bytes(paired_raw)
        self.device_auth.write_bytes(auth_raw)
        os.chmod(self.paired.parent, 0o400)
        os.chmod(self.device_auth.parent, 0o400)
        try:
            self._assert_all_fall_back()
        finally:
            os.chmod(self.paired.parent, 0o700)
            os.chmod(self.device_auth.parent, 0o700)
        self.assertEqual(self.paired.read_bytes(), paired_raw)
        self.assertEqual(self.device_auth.read_bytes(), auth_raw)
        self.assertFalse(self.device_auth_bak.exists())

    def test_ensure_gateway_write_scope_survives_unreadable_cache_dirs(self) -> None:
        responses = [
            subprocess.CompletedProcess([], 1, stdout="", stderr="pairing required"),
            subprocess.CompletedProcess([], 0, stdout="ok", stderr=""),
        ]
        err = PermissionError(errno.EACCES, "Permission denied")
        with mock.patch.object(Path, "exists", side_effect=err), mock.patch.object(
            Path, "read_text", side_effect=err
        ), mock.patch.object(Path, "read_bytes", side_effect=err), mock.patch.object(
            self.ioc, "run_gateway_write_smoke", side_effect=responses
        ) as smoke_mock, mock.patch.object(self.ioc.time, "sleep"), redirect_stdout(io.StringIO()):
            self.ioc.ensure_gateway_write_scope(self.args)
        self.assertEqual(smoke_mock.call_count, 2)

    def test_ensure_gateway_write_scope_continues_when_cache_writes_fail(self) -> None:
        self.paired.write_text(json.dumps({"ro-op": {"role": "operator", "scopes": ["operator.read"]}}), encoding="utf-8")
        self.device_auth.write_text(json.dumps({"tokens": {"operator": {"scopes": ["operator.read"]}}}), encoding="utf-8")
        responses = [
            subprocess.CompletedProcess([], 1, stdout="", stderr="pairing required"),
            subprocess.CompletedProcess([], 0, stdout="ok", stderr=""),
        ]
        err = PermissionError(errno.EACCES, "Permission denied")
        stderr = io.StringIO()
        with mock.patch.object(self.ioc, "write_private_json", side_effect=err), mock.patch.object(
            self.ioc, "run_gateway_write_smoke", side_effect=responses
        ) as smoke_mock, mock.patch.object(self.ioc.time, "sleep"), redirect_stdout(io.StringIO()), redirect_stderr(stderr):
            self.ioc.ensure_gateway_write_scope(self.args)
        self.assertEqual(smoke_mock.call_count, 2)
        self.assertIn("Warning:", stderr.getvalue())
        self.assertIn("Permission denied", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
