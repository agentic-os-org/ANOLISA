#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Regression tests for managed virtual-environment entry link safety."""

from __future__ import annotations

import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.dont_write_bytecode = True

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "others" / "anolisa-guide" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import check_docs
import setup_env


def _symlink_or_skip(test_case: unittest.TestCase, link_path: Path, target: Path) -> None:
    try:
        link_path.symlink_to(target, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError) as exc:
        test_case.skipTest(f"symlink creation unavailable: {exc}")


class TestVenvManagedEntryLinks(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name)
        self.user_cache = self.root / "anolisa"
        self.cache_dir = self.user_cache / "skills" / "anolisa-guide" / "reference"
        self.cache_dir.mkdir(parents=True)
        self.venv_dir = self.user_cache / ".venv"
        self._make_venv()

    def _make_venv(self, all_managed_entries: bool = False) -> None:
        (self.venv_dir / "bin").mkdir(parents=True, exist_ok=True)
        (self.venv_dir / "bin" / "python").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (self.venv_dir / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
        if all_managed_entries:
            for name in ("lib", "lib64", "include", "share", "Scripts"):
                (self.venv_dir / name).mkdir()

    def _setup_env_patches(self):
        return (
            mock.patch.object(setup_env, "USER_CACHE_DIR", self.user_cache),
            mock.patch.object(setup_env, "CACHE_DIR", self.cache_dir),
            mock.patch.object(setup_env, "VENV_DIR", self.venv_dir),
        )

    def _enter_setup_env_patches(self, stack: contextlib.ExitStack) -> None:
        for patcher in self._setup_env_patches():
            stack.enter_context(patcher)

    def test_setup_check_venv_rejects_symlinked_managed_subdirectory(self) -> None:
        target = self.root / "external-lib"
        target.mkdir()
        _symlink_or_skip(self, self.venv_dir / "lib", target)

        with contextlib.ExitStack() as stack:
            self._enter_setup_env_patches(stack)
            run_mock = stack.enter_context(mock.patch.object(setup_env.subprocess, "run"))
            self.assertFalse(setup_env.check_venv())
            run_mock.assert_not_called()

    def test_setup_check_venv_rejects_symlinked_pyvenv_cfg(self) -> None:
        target = self.root / "external-pyvenv.cfg"
        target.write_text("home = /usr/bin\n", encoding="utf-8")
        (self.venv_dir / "pyvenv.cfg").unlink()
        _symlink_or_skip(self, self.venv_dir / "pyvenv.cfg", target)

        with contextlib.ExitStack() as stack:
            self._enter_setup_env_patches(stack)
            run_mock = stack.enter_context(mock.patch.object(setup_env.subprocess, "run"))
            self.assertFalse(setup_env.check_venv())
            run_mock.assert_not_called()

    def test_setup_check_reports_not_ready_for_symlinked_managed_entry(self) -> None:
        target = self.root / "external-include"
        target.mkdir()
        _symlink_or_skip(self, self.venv_dir / "include", target)
        stdout = io.StringIO()

        with contextlib.ExitStack() as stack:
            stack.enter_context(contextlib.redirect_stdout(stdout))
            self._enter_setup_env_patches(stack)
            run_mock = stack.enter_context(mock.patch.object(setup_env.subprocess, "run"))
            with self.assertRaises(SystemExit) as raised:
                setup_env.main(["--check"])

        self.assertEqual(raised.exception.code, 1)
        self.assertEqual(stdout.getvalue(), "NOT_READY\n")
        run_mock.assert_not_called()

    def test_install_dependencies_refuses_unsafe_venv_without_running_pip(self) -> None:
        target = self.root / "external-share"
        target.mkdir()
        _symlink_or_skip(self, self.venv_dir / "share", target)

        with contextlib.ExitStack() as stack:
            self._enter_setup_env_patches(stack)
            run_mock = stack.enter_context(mock.patch.object(setup_env.subprocess, "run"))
            self.assertFalse(setup_env.install_dependencies())
            run_mock.assert_not_called()

    def test_check_docs_rejects_symlinked_managed_subdirectory(self) -> None:
        target = self.root / "external-include"
        target.mkdir()
        _symlink_or_skip(self, self.venv_dir / "include", target)

        with (
            mock.patch.object(check_docs, "VENV_DIR", self.venv_dir),
            mock.patch.object(
                check_docs,
                "_load_setup_env_module",
                return_value=SimpleNamespace(VENV_PROBE="probe"),
            ),
            mock.patch.object(check_docs.subprocess, "run") as run_mock,
        ):
            self.assertFalse(check_docs.check_venv())
            run_mock.assert_not_called()

    def test_safe_venv_is_accepted_by_both_checks(self) -> None:
        self._make_venv(all_managed_entries=True)

        with contextlib.ExitStack() as stack:
            self._enter_setup_env_patches(stack)
            stack.enter_context(
                mock.patch.object(
                    setup_env.subprocess,
                    "run",
                    return_value=SimpleNamespace(returncode=0),
                )
            )
            self.assertTrue(setup_env.check_venv())

        with (
            mock.patch.object(check_docs, "VENV_DIR", self.venv_dir),
            mock.patch.object(
                check_docs,
                "_load_setup_env_module",
                return_value=SimpleNamespace(VENV_PROBE="probe"),
            ),
            mock.patch.object(
                check_docs.subprocess,
                "run",
                return_value=SimpleNamespace(returncode=0),
            ),
        ):
            self.assertTrue(check_docs.check_venv())


if __name__ == "__main__":
    unittest.main(verbosity=2)
