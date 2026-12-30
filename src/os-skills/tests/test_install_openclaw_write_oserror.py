# SPDX-License-Identifier: Apache-2.0
"""Verify apply_config reports config write OSError failures cleanly without tracebacks."""

import contextlib
import errno
import io
import json
import os
import runpy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-openclaw/scripts/install_openclaw.py"
EXISTING_CONFIG = b'{"gateway": {"mode": "local", "port": 18789}}\n'
EXISTING_BACKUP = b'{"gateway": {"mode": "local", "port": 18000}}\n'
PLACEHOLDER_KEY = "write-oserror-test-key-placeholder"
EXPECTED_HINT = "Fix the path or permissions, then rerun the installer."


class OpenClawConfigWriteOSErrorTest(unittest.TestCase):
    """Cover write_private_json and backup_existing OSError paths in _merge_config_locked."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config_path = self.root / "openclaw.json"
        self.backup_path = self.root / "openclaw.json.bak"

    def _run_installer(self, config_path: Path) -> subprocess.CompletedProcess:
        cmd = [
            sys.executable, "-B", str(SCRIPT), "--config", str(config_path),
            "--api-key", PLACEHOLDER_KEY, "--skip-install-openclaw", "--skip-gateway", "--skip-preflight",
        ]
        env = {"HOME": str(self.root), "PATH": os.defpath, "PYTHONUTF8": "1"}
        return subprocess.run(cmd, env=env, capture_output=True, check=False, encoding="utf-8", timeout=30)

    def _load_module(self):
        return runpy.run_path(str(SCRIPT))

    def _run_main_expect_system_exit(self, mod, config_path: Path) -> SystemExit:
        argv = [str(SCRIPT), "--config", str(config_path), "--api-key", PLACEHOLDER_KEY, "--skip-install-openclaw", "--skip-gateway", "--skip-preflight"]
        with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                mod["main"]()
        return ctx.exception

    def _assert_clean_cli_failure(self, result: subprocess.CompletedProcess, config_path: Path) -> None:
        combined = result.stdout + result.stderr
        self.assertEqual(result.returncode, 1, f"expected exit code 1 on write OSError, got: {combined}")
        self.assertIn(f"Cannot write OpenClaw config {config_path}:", result.stderr)
        self.assertIn(EXPECTED_HINT, result.stderr)
        self.assertNotIn("Traceback", result.stderr, "raw Python traceback must not leak to stderr")
        self.assertNotIn("Config written", result.stdout, "installer must not claim config was written")

    def _assert_write_system_exit(self, exc: SystemExit, err: BaseException, detail: str) -> None:
        message = str(exc)
        self.assertIn(f"Cannot write OpenClaw config {self.config_path}:", message)
        self.assertIn(detail, message)
        self.assertIn(EXPECTED_HINT, message)
        self.assertIs(exc.__cause__, err, "SystemExit should chain the original OSError via `from exc`")

    def _assert_config_and_backup_intact(self) -> None:
        self.assertEqual(self.config_path.read_bytes(), EXISTING_CONFIG)
        self.assertEqual(self.backup_path.read_bytes(), EXISTING_BACKUP)
        self.assertEqual(set(self.root.iterdir()), {self.config_path, self.backup_path})

    def test_backup_path_as_directory_exits_cleanly_without_traceback(self) -> None:
        self.config_path.write_bytes(EXISTING_CONFIG)
        self.backup_path.mkdir()
        result = self._run_installer(self.config_path)
        self._assert_clean_cli_failure(result, self.config_path)
        self.assertEqual(self.config_path.read_bytes(), EXISTING_CONFIG)
        self.assertTrue(self.backup_path.is_dir())
        self.assertEqual(set(self.root.iterdir()), {self.config_path, self.backup_path})
        self.backup_path.rmdir()
        retry = self._run_installer(self.config_path)
        self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
        self.assertEqual(self.backup_path.read_bytes(), EXISTING_CONFIG)
        self.assertEqual(json.loads(self.config_path.read_text(encoding="utf-8"))["gateway"]["port"], 18789)

    def test_readonly_parent_dir_exits_cleanly_when_non_root(self) -> None:
        if os.name != "posix" or os.geteuid() == 0:
            self.skipTest("non-root POSIX permission check required for 0o555 directory")
        readonly_dir = self.root / "readonly-openclaw"
        readonly_dir.mkdir(mode=0o700)
        config_path = readonly_dir / "openclaw.json"
        config_path.write_bytes(EXISTING_CONFIG)
        os.chmod(readonly_dir, 0o555)
        try:
            result = self._run_installer(config_path)
            self._assert_clean_cli_failure(result, config_path)
            self.assertEqual(config_path.read_bytes(), EXISTING_CONFIG)
            self.assertEqual(list(readonly_dir.iterdir()), [config_path])
        finally:
            os.chmod(readonly_dir, 0o700)
        retry = self._run_installer(config_path)
        self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
        self.assertIn("Config written:", retry.stdout)

    def test_staging_mkstemp_permission_error_exits_and_releases_lock(self) -> None:
        mod = self._load_module()
        apply_config = mod["apply_config"]
        self.config_path.write_bytes(EXISTING_CONFIG)
        self.backup_path.write_bytes(EXISTING_BACKUP)
        err = PermissionError(errno.EACCES, "Permission denied", str(self.root))
        with mock.patch.object(tempfile, "mkstemp", side_effect=err):
            exc = self._run_main_expect_system_exit(mod, self.config_path)
        self._assert_write_system_exit(exc, err, "Permission denied")
        self._assert_config_and_backup_intact()
        with mock.patch.object(tempfile, "mkstemp", side_effect=err), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(PermissionError):
                apply_config({"plugins": {"allow": ["demo"]}}, self.config_path)
        self._assert_config_and_backup_intact()
        with contextlib.redirect_stdout(io.StringIO()):
            apply_config({"plugins": {"allow": ["demo"]}}, self.config_path)
        self.assertEqual(json.loads(self.config_path.read_text(encoding="utf-8"))["plugins"]["allow"], ["demo"])

    def test_staged_write_enospc_cleans_temp_file_and_releases_lock(self) -> None:
        mod = self._load_module()
        apply_config = mod["apply_config"]
        self.config_path.write_bytes(EXISTING_CONFIG)
        self.backup_path.write_bytes(EXISTING_BACKUP)
        err = OSError(errno.ENOSPC, "No space left on device")
        with mock.patch.object(apply_config.__globals__["json"], "dump", side_effect=err):
            exc = self._run_main_expect_system_exit(mod, self.config_path)
        self._assert_write_system_exit(exc, err, "No space left on device")
        self._assert_config_and_backup_intact()
        with contextlib.redirect_stdout(io.StringIO()):
            apply_config({"plugins": {"allow": ["enospc"]}}, self.config_path)
        self.assertEqual(json.loads(self.config_path.read_text(encoding="utf-8"))["plugins"]["allow"], ["enospc"])

    def test_backup_and_replace_oserror_clean_staging_and_release_lock(self) -> None:
        mod = self._load_module()
        apply_config = mod["apply_config"]
        self.config_path.write_bytes(EXISTING_CONFIG)
        backup_err = IsADirectoryError(errno.EISDIR, "Is a directory", str(self.backup_path))
        with self.subTest(phase="backup_write"):
            with mock.patch.dict(apply_config.__globals__, write_private_bytes=mock.Mock(side_effect=backup_err)):
                exc = self._run_main_expect_system_exit(mod, self.config_path)
            self._assert_write_system_exit(exc, backup_err, "Is a directory")
            self.assertEqual(self.config_path.read_bytes(), EXISTING_CONFIG)
            self.assertEqual(set(self.root.iterdir()), {self.config_path})
        real_replace = os.replace
        replace_err = PermissionError(errno.EACCES, "Operation not permitted", str(self.config_path))
        def fail_on_config_replace(src, dst):
            if Path(dst) == self.config_path:
                raise replace_err
            return real_replace(src, dst)
        with self.subTest(phase="final_replace"):
            with mock.patch.object(os, "replace", side_effect=fail_on_config_replace):
                exc = self._run_main_expect_system_exit(mod, self.config_path)
            self._assert_write_system_exit(exc, replace_err, "Operation not permitted")
            self.assertEqual(self.config_path.read_bytes(), EXISTING_CONFIG)
            self.assertEqual(set(self.root.iterdir()), {self.config_path, self.backup_path})
        with contextlib.redirect_stdout(io.StringIO()):
            apply_config({"plugins": {"allow": ["recovered"]}}, self.config_path)
        self.assertEqual(json.loads(self.config_path.read_text(encoding="utf-8"))["plugins"]["allow"], ["recovered"])

    def test_final_replace_failure_preserves_the_previous_backup(self) -> None:
        mod = self._load_module()
        self.config_path.write_bytes(EXISTING_CONFIG)
        self.backup_path.write_bytes(EXISTING_BACKUP)
        err = PermissionError(errno.EACCES, "Config busy", str(self.config_path))
        replace = os.replace

        def fail_config(src, dst):
            if Path(dst) == self.config_path:
                self.assertEqual(self.backup_path.read_bytes(), EXISTING_CONFIG)
                raise err
            return replace(src, dst)

        with mock.patch.object(os, "replace", side_effect=fail_config):
            exc = self._run_main_expect_system_exit(mod, self.config_path)
        self._assert_write_system_exit(exc, err, "Config busy")
        self._assert_config_and_backup_intact()
        with contextlib.redirect_stdout(io.StringIO()):
            mod["apply_config"]({"plugins": {"allow": ["retry"]}}, self.config_path)
        self.assertEqual(self.backup_path.read_bytes(), EXISTING_CONFIG)
        self.assertEqual(json.loads(self.config_path.read_bytes())["plugins"]["allow"], ["retry"])

    def test_rollback_failure_keeps_a_recoverable_copy(self) -> None:
        mod = self._load_module()
        self.config_path.write_bytes(EXISTING_CONFIG)
        self.backup_path.write_bytes(EXISTING_BACKUP)
        err = PermissionError(errno.EACCES, "Config busy", str(self.config_path))
        replace = os.replace

        def fail_both(src, dst):
            if Path(dst) == self.config_path:
                raise err
            if Path(dst) == self.backup_path and self.backup_path.read_bytes() == EXISTING_CONFIG:
                raise OSError("Rollback failed")
            return replace(src, dst)

        stderr = io.StringIO()
        with mock.patch.object(os, "replace", side_effect=fail_both):
            with contextlib.redirect_stderr(stderr):
                exc = self._run_main_expect_system_exit(mod, self.config_path)
        self._assert_write_system_exit(exc, err, "Config busy")
        self.assertEqual(self.config_path.read_bytes(), EXISTING_CONFIG)
        self.assertEqual(self.backup_path.read_bytes(), EXISTING_CONFIG)
        files = {p for p in self.root.rglob("*") if p.is_file()}
        extras = files - {self.config_path, self.backup_path}
        self.assertEqual(len(extras), 1)
        saved = extras.pop()
        self.assertEqual(saved.read_bytes(), EXISTING_BACKUP)
        self.assertIn(str(saved), stderr.getvalue())
        self.assertNotIn("18789", stderr.getvalue())

    def test_initial_create_write_oserror_exits_cleanly_and_releases_lock(self) -> None:
        mod = self._load_module()
        apply_config = mod["apply_config"]
        err = OSError(errno.EROFS, "Read-only file system")
        with mock.patch.object(tempfile, "mkstemp", side_effect=err):
            exc = self._run_main_expect_system_exit(mod, self.config_path)
        self._assert_write_system_exit(exc, err, "Read-only file system")
        self.assertEqual(list(self.root.iterdir()), [])
        with contextlib.redirect_stdout(io.StringIO()):
            apply_config({"gateway": {"mode": "local"}}, self.config_path)
        self.assertEqual(json.loads(self.config_path.read_text(encoding="utf-8"))["gateway"]["mode"], "local")


if __name__ == "__main__":
    unittest.main()
