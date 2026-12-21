#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for anolisa-guide setup_env interrupt rollback, lock safety, and junctions."""

from __future__ import annotations

import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest import mock

# Must precede loading the script so no __pycache__ is written into tracked skill dirs.
sys.dont_write_bytecode = True

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "others"
    / "anolisa-guide"
    / "scripts"
    / "setup_env.py"
)


def _load_setup_env() -> ModuleType:
    spec = importlib.util.spec_from_file_location("guide_setup_env_hardening", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_fake_venv(venv_dir: Path, sentinel_text: str = "working-venv") -> Path:
    bin_dir = venv_dir / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    py = bin_dir / "python"
    py.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (venv_dir / "sentinel.txt").write_text(sentinel_text, encoding="utf-8")
    return py


def _create_junction(
    test_case: unittest.TestCase, link_path: Path, target: Path
) -> None:
    proc = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link_path), str(target)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        test_case.skipTest(f"mklink /J unavailable: {proc.stderr}")


class TestSetupEnvInterruptRollbackAndLockSafety(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name)
        self.user_cache = self.root / "anolisa"
        self.user_cache.mkdir()
        self.venv_dir = self.user_cache / ".venv"
        self.cache_dir = self.user_cache / "skills" / "anolisa-guide" / "reference"

    def test_force_keyboard_interrupt_during_create_restores_working_venv(self) -> None:
        mod = _load_setup_env()
        _make_fake_venv(self.venv_dir, "original-working-venv")

        def interrupted_create() -> bool:
            (self.venv_dir / "bin").mkdir(parents=True, exist_ok=True)
            (self.venv_dir / "partial.txt").write_text("partial", encoding="utf-8")
            raise KeyboardInterrupt("user canceled rebuild")

        with (
            mock.patch.object(mod, "USER_CACHE_DIR", self.user_cache),
            mock.patch.object(mod, "VENV_DIR", self.venv_dir),
            mock.patch.object(mod, "CACHE_DIR", self.cache_dir),
            mock.patch.object(mod, "create_venv", side_effect=interrupted_create),
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
            self.assertRaises(KeyboardInterrupt),
        ):
            mod._run_locked_setup(SimpleNamespace(force=True))

        self.assertEqual(
            (self.venv_dir / "sentinel.txt").read_text(encoding="utf-8"),
            "original-working-venv",
        )
        self.assertFalse((self.venv_dir / "partial.txt").exists())
        self.assertEqual(list(self.user_cache.glob("*.backup.*")), [])

    def test_force_interrupt_and_runtime_error_during_install_restore_venv(
        self,
    ) -> None:
        for exc_type in (KeyboardInterrupt, RuntimeError):
            with self.subTest(exc_type=exc_type.__name__):
                mod = _load_setup_env()
                case_cache = self.root / f"case-{exc_type.__name__}"
                case_cache.mkdir()
                venv_dir = case_cache / ".venv"
                cache_dir = case_cache / "skills" / "anolisa-guide" / "reference"
                _make_fake_venv(venv_dir, "original-before-pip")

                def create_partial(target: Path = venv_dir) -> bool:
                    _make_fake_venv(target, "half-installed-venv")
                    return True

                with (
                    mock.patch.object(mod, "USER_CACHE_DIR", case_cache),
                    mock.patch.object(mod, "VENV_DIR", venv_dir),
                    mock.patch.object(mod, "CACHE_DIR", cache_dir),
                    mock.patch.object(mod, "create_venv", side_effect=create_partial),
                    mock.patch.object(
                        mod,
                        "install_dependencies",
                        side_effect=exc_type("canceled during pip"),
                    ),
                    redirect_stdout(io.StringIO()),
                    redirect_stderr(io.StringIO()),
                    self.assertRaises(exc_type),
                ):
                    mod._run_locked_setup(SimpleNamespace(force=True))

                self.assertEqual(
                    (venv_dir / "sentinel.txt").read_text(encoding="utf-8"),
                    "original-before-pip",
                )
                self.assertEqual(list(case_cache.glob("*.backup.*")), [])

    def test_force_keyboard_interrupt_during_post_check_restores_working_venv(
        self,
    ) -> None:
        mod = _load_setup_env()
        _make_fake_venv(self.venv_dir, "original-before-check")

        def create_partial() -> bool:
            _make_fake_venv(self.venv_dir, "half-checked-venv")
            return True

        with (
            mock.patch.object(mod, "USER_CACHE_DIR", self.user_cache),
            mock.patch.object(mod, "VENV_DIR", self.venv_dir),
            mock.patch.object(mod, "CACHE_DIR", self.cache_dir),
            mock.patch.object(
                mod,
                "check_venv",
                side_effect=[False, KeyboardInterrupt("canceled during check")],
            ),
            mock.patch.object(mod, "create_venv", side_effect=create_partial),
            mock.patch.object(mod, "install_dependencies", return_value=True),
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
            self.assertRaises(KeyboardInterrupt),
        ):
            mod._run_locked_setup(SimpleNamespace(force=True))

        self.assertEqual(
            (self.venv_dir / "sentinel.txt").read_text(encoding="utf-8"),
            "original-before-check",
        )
        self.assertEqual(list(self.user_cache.glob("*.backup.*")), [])

    def test_fresh_install_interrupt_removes_partial_venv(self) -> None:
        mod = _load_setup_env()

        def create_partial() -> bool:
            _make_fake_venv(self.venv_dir, "fresh-partial")
            return True

        with (
            mock.patch.object(mod, "USER_CACHE_DIR", self.user_cache),
            mock.patch.object(mod, "VENV_DIR", self.venv_dir),
            mock.patch.object(mod, "CACHE_DIR", self.cache_dir),
            mock.patch.object(mod, "create_venv", side_effect=create_partial),
            mock.patch.object(
                mod,
                "install_dependencies",
                side_effect=KeyboardInterrupt("canceled fresh pip"),
            ),
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
            self.assertRaises(KeyboardInterrupt),
        ):
            mod._run_locked_setup(SimpleNamespace(force=False))

        self.assertFalse(self.venv_dir.exists())

    def test_non_force_interrupt_preserves_preexisting_broken_venv(self) -> None:
        mod = _load_setup_env()
        _make_fake_venv(self.venv_dir, "preexisting-broken-venv")

        with (
            mock.patch.object(mod, "USER_CACHE_DIR", self.user_cache),
            mock.patch.object(mod, "VENV_DIR", self.venv_dir),
            mock.patch.object(mod, "CACHE_DIR", self.cache_dir),
            mock.patch.object(mod, "check_venv", return_value=False),
            mock.patch.object(
                mod, "create_venv", side_effect=KeyboardInterrupt("canceled repair")
            ),
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
            self.assertRaises(KeyboardInterrupt),
        ):
            mod._run_locked_setup(SimpleNamespace(force=False))

        self.assertTrue(self.venv_dir.is_dir())
        self.assertEqual(
            (self.venv_dir / "sentinel.txt").read_text(encoding="utf-8"),
            "preexisting-broken-venv",
        )

    def test_main_force_interrupt_restores_backup_and_releases_dir_lock(self) -> None:
        mod = _load_setup_env()
        _make_fake_venv(self.venv_dir, "original-via-main")
        released: list[int] = []

        with (
            mock.patch.object(mod, "USER_CACHE_DIR", self.user_cache),
            mock.patch.object(mod, "VENV_DIR", self.venv_dir),
            mock.patch.object(mod, "CACHE_DIR", self.cache_dir),
            mock.patch.object(mod, "acquire_dir_lock", return_value=(42, False)),
            mock.patch.object(mod, "release_dir_lock", side_effect=released.append),
            mock.patch.object(
                mod, "create_venv", side_effect=KeyboardInterrupt("ctrl-c")
            ),
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
            self.assertRaises(KeyboardInterrupt),
        ):
            mod.main(["--force"])

        self.assertEqual(released, [42])
        self.assertEqual(
            (self.venv_dir / "sentinel.txt").read_text(encoding="utf-8"),
            "original-via-main",
        )
        self.assertEqual(list(self.user_cache.glob("*.backup.*")), [])

    def test_normal_failure_exit_does_not_double_invoke_restore(self) -> None:
        mod = _load_setup_env()
        _make_fake_venv(self.venv_dir, "original-single-restore")
        real_restore = mod._restore_or_cleanup_failed_venv
        calls = 0

        def counting_restore(*args: object, **kwargs: object) -> None:
            nonlocal calls
            calls += 1
            real_restore(*args, **kwargs)

        with (
            mock.patch.object(mod, "USER_CACHE_DIR", self.user_cache),
            mock.patch.object(mod, "VENV_DIR", self.venv_dir),
            mock.patch.object(mod, "CACHE_DIR", self.cache_dir),
            mock.patch.object(mod, "create_venv", return_value=False),
            mock.patch.object(
                mod, "_restore_or_cleanup_failed_venv", side_effect=counting_restore
            ),
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit) as ctx,
        ):
            mod._run_locked_setup(SimpleNamespace(force=True))

        self.assertEqual(ctx.exception.code, 1)
        self.assertEqual(calls, 1)

    def test_acquire_dir_lock_closes_fd_on_keyboard_interrupt_even_if_close_errors(
        self,
    ) -> None:
        mod = _load_setup_env()
        closed_fds: list[int] = []
        fake_fcntl = SimpleNamespace(
            LOCK_EX=2,
            LOCK_NB=4,
            flock=mock.Mock(side_effect=KeyboardInterrupt("interrupt in flock")),
        )
        with (
            mock.patch.object(mod, "fcntl", fake_fcntl),
            mock.patch.object(mod.os, "open", return_value=77),
            mock.patch.object(mod.os, "close", side_effect=closed_fds.append),
            self.assertRaises(KeyboardInterrupt),
        ):
            mod.acquire_dir_lock(self.user_cache, timeout=1.0)
        self.assertEqual(closed_fds, [77])

        with (
            mock.patch.object(mod, "fcntl", fake_fcntl),
            mock.patch.object(mod.os, "open", return_value=88),
            mock.patch.object(mod.os, "close", side_effect=OSError("bad fd")),
            self.assertRaises(KeyboardInterrupt),
        ):
            mod.acquire_dir_lock(self.user_cache, timeout=1.0)

    def test_inherited_dir_lock_matches_rejects_non_ascii_digits(self) -> None:
        mod = _load_setup_env()
        for bad_fd in ("", "   ", "０", "８０", "٠", "²", "-1", "abc"):
            with (
                self.subTest(bad_fd=bad_fd),
                mock.patch.dict(os.environ, {mod.INHERITED_LOCK_FD_ENV: bad_fd}),
                mock.patch.object(mod.os, "fstat") as fstat_mock,
            ):
                self.assertFalse(mod.inherited_dir_lock_matches(self.user_cache))
                fstat_mock.assert_not_called()

        fake_stat = SimpleNamespace(st_dev=11, st_ino=22)
        with (
            mock.patch.dict(os.environ, {mod.INHERITED_LOCK_FD_ENV: "9"}),
            mock.patch.object(mod.os, "fstat", return_value=fake_stat),
            mock.patch.object(mod.os, "lstat", return_value=fake_stat),
        ):
            self.assertTrue(mod.inherited_dir_lock_matches(self.user_cache))

    def test_remove_venv_entry_and_probe_unsafe_subdirs_handle_files_and_symlinks(
        self,
    ) -> None:
        mod = _load_setup_env()
        reg_file = self.user_cache / "stale.file"
        reg_file.write_text("stale", encoding="utf-8")
        mod._remove_venv_entry(reg_file)
        self.assertFalse(reg_file.exists())

        venv_dir = self.root / "probe-venv"
        (venv_dir / "lib").mkdir(parents=True)
        lib64 = venv_dir / "lib64"
        try:
            lib64.symlink_to("lib", target_is_directory=True)
        except OSError:
            return
        self.assertFalse(mod._probe_unsafe_venv_subdirs(venv_dir))
        mod._remove_venv_entry(lib64)
        self.assertFalse(lib64.is_symlink())
        self.assertTrue((venv_dir / "lib").is_dir())

    def test_windows_ntfs_junction_safety_across_inspect_remove_backup_and_probe(
        self,
    ) -> None:
        if os.name != "nt":
            self.skipTest("NTFS junctions are Windows-specific")
        mod = _load_setup_env()

        # 1. _inspect_dir_path + _stage_existing_venv_backup on live junction
        target = self.root / "real-target"
        target.mkdir()
        keep = target / "keep.txt"
        keep.write_text("preserve-me", encoding="utf-8")
        junction = self.user_cache / ".venv"
        _create_junction(self, junction, target)

        unsafe, err = mod._inspect_dir_path(junction)
        self.assertTrue(unsafe)
        self.assertIsNone(err)
        self.assertIsNone(mod._stage_existing_venv_backup(junction))
        self.assertFalse(junction.exists())
        self.assertFalse(mod._is_link_or_junction(junction))
        self.assertEqual(keep.read_text(encoding="utf-8"), "preserve-me")

        # 2. _remove_venv_entry on live and dangling junctions
        live_junc = self.user_cache / "live-junc"
        _create_junction(self, live_junc, target)
        mod._remove_venv_entry(live_junc)
        self.assertFalse(mod._is_link_or_junction(live_junc))
        self.assertEqual(keep.read_text(encoding="utf-8"), "preserve-me")

        ephemeral = self.root / "ephemeral-target"
        ephemeral.mkdir()
        dangling_junc = self.user_cache / "dangling-junc"
        _create_junction(self, dangling_junc, ephemeral)
        ephemeral.rmdir()
        mod._remove_venv_entry(dangling_junc)
        self.assertFalse(mod._is_link_or_junction(dangling_junc))

        # 3. _stage_existing_venv_backup refuses junction at backup_dir
        _make_fake_venv(self.venv_dir, "real-venv")
        backup_dir = self.user_cache / f".{self.venv_dir.name}.backup.{os.getpid()}"
        _create_junction(self, backup_dir, target)
        with self.assertRaisesRegex(OSError, "symlinked backup"):
            mod._stage_existing_venv_backup(self.venv_dir)
        backup_dir.unlink()
        self.assertEqual(keep.read_text(encoding="utf-8"), "preserve-me")

        # 4. _probe_unsafe_venv_subdirs rejects lib64 junction and lib junction
        probe_venv = self.root / "junc-probe-venv"
        (probe_venv / "lib").mkdir(parents=True)
        _create_junction(self, probe_venv / "lib64", probe_venv / "lib")
        self.assertTrue(mod._probe_unsafe_venv_subdirs(probe_venv))
        (probe_venv / "lib64").unlink()

        lib_junc_venv = self.root / "lib-junc-venv"
        lib_junc_venv.mkdir()
        _create_junction(self, lib_junc_venv / "lib", target)
        self.assertTrue(mod._probe_unsafe_venv_subdirs(lib_junc_venv))
        (lib_junc_venv / "lib").unlink()


if __name__ == "__main__":
    unittest.main()
