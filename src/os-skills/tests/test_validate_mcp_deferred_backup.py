# SPDX-License-Identifier: Apache-2.0
"""Regression tests for staging MCP config before creating .bak backups."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
SCRIPT = Path(__file__).resolve().parents[1] / "ai" / "setup-mcp" / "scripts" / "validate_mcp.py"
MALFORMED = b'{"mcpServers": {"old": {"command": "npx"}}, }'
PAYLOAD = json.dumps({"mcpServers": {"fresh": {"command": "uvx"}}})

_SPEC = importlib.util.spec_from_file_location("validate_mcp_deferred", SCRIPT)
MODULE = importlib.util.module_from_spec(_SPEC)
assert _SPEC is not None and _SPEC.loader is not None
_SPEC.loader.exec_module(MODULE)


def _fail_on_target(config: Path, real_replace, message: str):
    def _wrapped(src: str, dst: str) -> None:
        if Path(dst).resolve() == config.resolve():
            raise OSError(message)
        real_replace(src, dst)
    return _wrapped


class TestDeferredMalformedBackup(unittest.TestCase):
    def _make_config(self, tmp: str) -> tuple:
        root = Path(tmp)
        config = root / "settings.json"
        config.write_bytes(MALFORMED)
        return root, config, root / "settings.json.bak"

    def _merge_expect_exit(self, config: Path) -> str:
        stderr = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as raised:
                MODULE.merge(PAYLOAD, str(config))
        self.assertEqual(raised.exception.code, 1)
        return stderr.getvalue()

    def _assert_untouched(self, root: Path, config: Path, names: list) -> None:
        self.assertEqual(config.read_bytes(), MALFORMED)
        self.assertEqual(sorted(p.name for p in root.iterdir()), names)

    def test_fsync_failure_skips_backup_and_retry_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, config, backup = self._make_config(tmp)
            with mock.patch.object(MODULE.os, "fsync", side_effect=OSError("io error")):
                stderr = self._merge_expect_exit(config)
            self.assertIn("ERROR: Cannot write", stderr)
            self.assertNotIn("Original kept at", stderr)
            self._assert_untouched(root, config, ["settings.json"])
            retry_err = io.StringIO()
            with redirect_stdout(io.StringIO()), redirect_stderr(retry_err):
                MODULE.merge(PAYLOAD, str(config))
            self.assertIn("Original kept at", retry_err.getvalue())
            self.assertEqual(backup.read_bytes(), MALFORMED)
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
            self.assertIn("fresh", json.loads(config.read_bytes())["mcpServers"])

    @unittest.skipUnless(os.name == "posix" and hasattr(os, "fchmod"), "POSIX fchmod is required")
    def test_fchmod_failure_skips_backup_creation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, config, _backup = self._make_config(tmp)
            config.chmod(0o644)
            with mock.patch.object(MODULE.os, "fchmod", side_effect=OSError("eperm")), \
                    mock.patch.object(MODULE, "_backup_privately") as backup_mock:
                self._merge_expect_exit(config)
            backup_mock.assert_not_called()
            self._assert_untouched(root, config, ["settings.json"])

    def test_target_replace_failure_removes_new_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, config, _backup = self._make_config(tmp)
            fail = _fail_on_target(config, os.replace, "device busy")
            with mock.patch.object(MODULE.os, "replace", side_effect=fail):
                stderr = self._merge_expect_exit(config)
            self.assertIn("ERROR: Cannot write", stderr)
            self.assertNotIn("Original kept at", stderr)
            self._assert_untouched(root, config, ["settings.json"])

    def test_backup_appearing_during_staging_aborts_without_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, config, backup = self._make_config(tmp)
            real_fsync = os.fsync
            def create_backup(fd: int) -> None:
                real_fsync(fd)
                if not backup.exists():
                    backup.write_bytes(b"concurrent-backup")
            with mock.patch.object(MODULE.os, "fsync", side_effect=create_backup):
                stderr = self._merge_expect_exit(config)
            self.assertIn("backup already exists", stderr)
            self.assertEqual(backup.read_bytes(), b"concurrent-backup")
            self._assert_untouched(root, config, ["settings.json", "settings.json.bak"])

    def test_competing_backup_wins_during_backup_copy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, config, backup = self._make_config(tmp)
            copy = MODULE.shutil.copyfileobj

            def competing_writer(src, dst):
                copy(src, dst)
                backup.write_bytes(b"another recovery copy")

            with mock.patch.object(MODULE.shutil, "copyfileobj", side_effect=competing_writer):
                stderr = self._merge_expect_exit(config)
            self.assertIn("Cannot back up", stderr)
            self.assertEqual(backup.read_bytes(), b"another recovery copy")
            self._assert_untouched(root, config, ["settings.json", "settings.json.bak"])

    def test_failed_publish_leaves_an_independent_backup_in_place(self) -> None:
        for changed in ("replace", "edit"):
            with self.subTest(changed=changed), tempfile.TemporaryDirectory() as tmp:
                root, config, backup = self._make_config(tmp)
                replace = os.replace
                newer = b"x" * len(MALFORMED)

                def fail_publish(src, dst):
                    if Path(dst) == config:
                        if changed == "replace":
                            other = root / "other"
                            other.write_bytes(newer)
                            replace(other, backup)
                        else:
                            backup.write_bytes(newer)
                        raise OSError("config busy")
                    return replace(src, dst)

                with mock.patch.object(MODULE.os, "replace", side_effect=fail_publish):
                    stderr = self._merge_expect_exit(config)
                self.assertIn("config busy", stderr)
                self.assertEqual(backup.read_bytes(), newer)
                self._assert_untouched(root, config, ["settings.json", "settings.json.bak"])

    def test_cleanup_oserror_preserves_write_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, config, backup = self._make_config(tmp)
            fail_replace = _fail_on_target(config, os.replace, "rename failed")
            real_remove = os.remove
            def fail_remove(path: str) -> None:
                if Path(path).resolve() == backup.resolve():
                    raise OSError("unlink denied")
                real_remove(path)
            with mock.patch.object(MODULE.os, "replace", side_effect=fail_replace), \
                    mock.patch.object(MODULE.os, "remove", side_effect=fail_remove):
                stderr = self._merge_expect_exit(config)
            self.assertIn("rename failed", stderr)
            self.assertNotIn("Original kept at", stderr)
            self._assert_untouched(root, config, ["settings.json", "settings.json.bak"])

    @unittest.skipUnless(os.name == "posix", "POSIX symlinks are required")
    def test_target_replace_failure_restores_bak_symlink_and_retry_succeeds(self) -> None:
        cases = (
            ("absolute", True),
            ("relative", True),
            ("dangling", False),
        )
        for kind, create_victim in cases:
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                root, config, backup = self._make_config(tmp)
                victim = root / "victim.txt"
                expected_names = ["settings.json", "settings.json.bak"]
                if create_victim:
                    victim.write_bytes(b"victim-content")
                    expected_names.append("victim.txt")
                if kind == "absolute":
                    link_target = str(victim)
                elif kind == "relative":
                    link_target = "victim.txt"
                else:
                    link_target = "missing-target.txt"
                os.symlink(link_target, backup)

                fail = _fail_on_target(config, os.replace, "device busy")
                with mock.patch.object(MODULE.os, "replace", side_effect=fail):
                    stderr = self._merge_expect_exit(config)
                self.assertIn("ERROR: Cannot write", stderr)
                self.assertNotIn("Original kept at", stderr)
                self.assertTrue(backup.is_symlink())
                self.assertEqual(os.readlink(backup), link_target)
                self._assert_untouched(root, config, sorted(expected_names))
                if create_victim:
                    self.assertEqual(victim.read_bytes(), b"victim-content")

                retry_err = io.StringIO()
                with redirect_stdout(io.StringIO()), redirect_stderr(retry_err):
                    MODULE.merge(PAYLOAD, str(config))
                self.assertIn("Original kept at", retry_err.getvalue())
                self.assertFalse(backup.is_symlink())
                self.assertEqual(backup.read_bytes(), MALFORMED)
                self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
                if create_victim:
                    self.assertEqual(victim.read_bytes(), b"victim-content")
                self.assertIn("fresh", json.loads(config.read_bytes())["mcpServers"])

    @unittest.skipUnless(os.name == "posix", "POSIX symlinks are required")
    def test_symlink_restore_oserror_preserves_write_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, config, backup = self._make_config(tmp)
            victim = root / "victim.txt"
            victim.write_bytes(b"victim-content")
            os.symlink(str(victim), backup)

            fail_replace = _fail_on_target(config, os.replace, "rename failed")
            with mock.patch.object(MODULE.os, "replace", side_effect=fail_replace), \
                    mock.patch.object(MODULE.os, "symlink", side_effect=OSError("symlink denied")):
                stderr = self._merge_expect_exit(config)
            self.assertIn("rename failed", stderr)
            self.assertNotIn("Original kept at", stderr)
            self.assertEqual(config.read_bytes(), MALFORMED)
            self.assertEqual(victim.read_bytes(), b"victim-content")
            self.assertTrue(backup.exists())
            self.assertFalse(backup.is_symlink())
            self.assertEqual(backup.read_bytes(), MALFORMED)
            self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)

    @unittest.skipUnless(os.name == "posix", "POSIX symlinks are required")
    def test_symlink_restore_fallback_restores_symlink_when_first_attempt_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, config, backup = self._make_config(tmp)
            victim = root / "victim.txt"
            victim.write_bytes(b"victim-content")
            os.symlink(str(victim), backup)
            real_symlink = os.symlink
            calls = []

            def fail_first_symlink(src: str, dst: str) -> None:
                calls.append(dst)
                if len(calls) == 1:
                    raise OSError("temp symlink denied")
                real_symlink(src, dst)

            fail_replace = _fail_on_target(config, os.replace, "rename failed")
            with mock.patch.object(MODULE.os, "replace", side_effect=fail_replace), \
                    mock.patch.object(MODULE.os, "symlink", side_effect=fail_first_symlink):
                stderr = self._merge_expect_exit(config)
            self.assertIn("rename failed", stderr)
            self.assertNotIn("Original kept at", stderr)
            self.assertTrue(backup.is_symlink())
            self.assertEqual(os.readlink(backup), str(victim))
            self.assertEqual(victim.read_bytes(), b"victim-content")
            self._assert_untouched(
                root, config, ["settings.json", "settings.json.bak", "victim.txt"]
            )

    @unittest.skipUnless(os.name == "posix", "POSIX symlinks are required")
    def test_symlink_restore_move_failure_keeps_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, config, backup = self._make_config(tmp)
            victim = root / "victim.txt"
            victim.write_bytes(b"victim-content")
            os.symlink(str(victim), backup)
            real_replace = os.replace

            def fail_replace(src: str, dst: str) -> None:
                if Path(dst).resolve() == config.resolve():
                    raise OSError("rename failed")
                if Path(src).resolve() == backup.resolve():
                    raise OSError("backup move denied")
                real_replace(src, dst)

            with mock.patch.object(MODULE.os, "replace", side_effect=fail_replace), \
                    mock.patch.object(MODULE.os, "symlink", side_effect=OSError("symlink denied")):
                stderr = self._merge_expect_exit(config)
            self.assertIn("rename failed", stderr)
            self.assertNotIn("Original kept at", stderr)
            self.assertTrue(backup.exists())
            self.assertFalse(backup.is_symlink())
            self.assertEqual(backup.read_bytes(), MALFORMED)
            self._assert_untouched(
                root, config, ["settings.json", "settings.json.bak", "victim.txt"]
            )


if __name__ == "__main__":
    unittest.main()
