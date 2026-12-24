#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Regression tests for anolisa-guide venv restore after cleanup errors."""

import contextlib
import importlib.util
import io
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "others" / "anolisa-guide" / "scripts"


def _load_setup_env():
    spec = importlib.util.spec_from_file_location("guide_setup_env_restore", SCRIPTS_DIR / "setup_env.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_venv(venv_dir, sentinel_text):
    (venv_dir / "bin").mkdir(parents=True, exist_ok=True)
    (venv_dir / "bin" / "python").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (venv_dir / "sentinel.txt").write_text(sentinel_text, encoding="utf-8")


class TestVenvRestoreAfterCleanupError(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name)
        self.user_cache = self.root / "anolisa"
        self.user_cache.mkdir()
        self.venv_dir = self.user_cache / ".venv"
        self.cache_dir = self.user_cache / "skills" / "anolisa-guide" / "reference"

    def _patched(self, mod, **extra):
        patches = [
            mock.patch.object(mod, "USER_CACHE_DIR", self.user_cache),
            mock.patch.object(mod, "VENV_DIR", self.venv_dir),
            mock.patch.object(mod, "CACHE_DIR", self.cache_dir),
        ]
        for name, value in extra.items():
            patches.append(mock.patch.object(mod, name, value))
        return patches

    def test_force_failure_restores_backup_after_partial_cleanup_oserror(self):
        mod = _load_setup_env()
        _make_venv(self.venv_dir, "original-working-venv")
        real_remove = mod._remove_venv_entry

        def create_partial():
            (self.venv_dir / "bin").mkdir(parents=True, exist_ok=True)
            (self.venv_dir / "partial.txt").write_text("partial", encoding="utf-8")
            return True

        def remove_then_fail(path):
            real_remove(path)
            raise PermissionError(13, "Permission denied", str(path))

        with contextlib.ExitStack() as stack:
            for patch in self._patched(
                mod,
                create_venv=create_partial,
                install_dependencies=mock.Mock(return_value=False),
                _remove_venv_entry=remove_then_fail,
            ):
                stack.enter_context(patch)
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
            with self.assertRaises(SystemExit) as raised:
                mod._run_locked_setup(types.SimpleNamespace(force=True))

        self.assertEqual(raised.exception.code, 1)
        self.assertEqual(
            (self.venv_dir / "sentinel.txt").read_text(encoding="utf-8"),
            "original-working-venv",
        )
        self.assertFalse((self.venv_dir / "partial.txt").exists())
        self.assertEqual(list(self.user_cache.glob("*.backup.*")), [])

    def test_restore_is_attempted_when_partial_venv_remains(self):
        mod = _load_setup_env()
        _make_venv(self.venv_dir, "original-working-venv")
        backup_dir = self.user_cache / ".venv.backup.123"
        mod.os.replace(self.venv_dir, backup_dir)
        _make_venv(self.venv_dir, "partial-rebuild")
        real_replace = mod.os.replace
        calls = []

        def record_replace(src, dst):
            calls.append((Path(src), Path(dst)))
            return real_replace(src, dst)

        with mock.patch.object(
            mod,
            "_remove_venv_entry",
            side_effect=PermissionError(13, "Permission denied", str(self.venv_dir)),
        ), mock.patch.object(mod.os, "replace", side_effect=record_replace):
            mod._restore_or_cleanup_failed_venv(self.venv_dir, backup_dir, clean_partial=True)

        self.assertIn((backup_dir, self.venv_dir), calls)
        self.assertTrue(backup_dir.exists())
        self.assertEqual(
            (backup_dir / "sentinel.txt").read_text(encoding="utf-8"),
            "original-working-venv",
        )

    def test_force_failure_without_cleanup_error_restores_backup(self):
        mod = _load_setup_env()
        _make_venv(self.venv_dir, "original-working-venv")

        def create_partial():
            (self.venv_dir / "bin").mkdir(parents=True, exist_ok=True)
            (self.venv_dir / "partial.txt").write_text("partial", encoding="utf-8")
            return True

        with contextlib.ExitStack() as stack:
            for patch in self._patched(
                mod,
                create_venv=create_partial,
                install_dependencies=mock.Mock(return_value=False),
            ):
                stack.enter_context(patch)
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
            with self.assertRaises(SystemExit) as raised:
                mod._run_locked_setup(types.SimpleNamespace(force=True))

        self.assertEqual(raised.exception.code, 1)
        self.assertEqual(
            (self.venv_dir / "sentinel.txt").read_text(encoding="utf-8"),
            "original-working-venv",
        )
        self.assertFalse((self.venv_dir / "partial.txt").exists())
        self.assertEqual(list(self.user_cache.glob("*.backup.*")), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
