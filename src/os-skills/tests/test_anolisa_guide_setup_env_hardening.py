#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for anolisa-guide setup_env rollback, lock safety, and junctions."""

from __future__ import annotations

import importlib.util
import io
import os
import stat
import subprocess
import sys
import tempfile
import types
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
    python_path = bin_dir / "python"
    python_path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (venv_dir / "sentinel.txt").write_text(sentinel_text, encoding="utf-8")
    return python_path


def _create_junction(test_case: unittest.TestCase, link_path: Path, target: Path) -> None:
    proc = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link_path), str(target)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        test_case.skipTest(f"mklink /J unavailable: {proc.stderr}")


class TestSetupEnvHardening(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name)
        self.user_cache = self.root / "anolisa"
        self.user_cache.mkdir()
        self.venv_dir = self.user_cache / ".venv"
        self.cache_dir = self.user_cache / "skills" / "anolisa-guide" / "reference"

    def _patched(self, mod: ModuleType, **extra):
        patches = [
            mock.patch.object(mod, "USER_CACHE_DIR", self.user_cache),
            mock.patch.object(mod, "VENV_DIR", self.venv_dir),
            mock.patch.object(mod, "CACHE_DIR", self.cache_dir),
        ]
        for name, value in extra.items():
            patches.append(mock.patch.object(mod, name, value))
        return patches

    def test_force_keyboard_interrupt_during_create_restores_backup(self) -> None:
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

    def test_force_base_exception_during_install_and_post_check_restores_backup(self) -> None:
        for stage, exc_type in (
            ("install", KeyboardInterrupt),
            ("install", RuntimeError),
            ("post_check", KeyboardInterrupt),
        ):
            with self.subTest(stage=stage, exc_type=exc_type.__name__):
                mod = _load_setup_env()
                case_cache = self.root / f"case-{stage}-{exc_type.__name__}"
                case_cache.mkdir()
                venv_dir = case_cache / ".venv"
                cache_dir = case_cache / "skills" / "anolisa-guide" / "reference"
                _make_fake_venv(venv_dir, f"original-before-{stage}")

                def create_partial(target: Path = venv_dir) -> bool:
                    _make_fake_venv(target, "half-built-venv")
                    return True

                extra = {}
                if stage == "install":
                    extra["install_dependencies"] = mock.Mock(
                        side_effect=exc_type("canceled during pip")
                    )
                else:
                    extra["check_venv"] = mock.Mock(
                        side_effect=[False, exc_type("canceled during check")]
                    )
                    extra["install_dependencies"] = mock.Mock(return_value=True)

                with (
                    mock.patch.object(mod, "USER_CACHE_DIR", case_cache),
                    mock.patch.object(mod, "VENV_DIR", venv_dir),
                    mock.patch.object(mod, "CACHE_DIR", cache_dir),
                    mock.patch.object(mod, "create_venv", side_effect=create_partial),
                    mock.patch.object(
                        mod, "install_dependencies", extra.get("install_dependencies", mock.Mock(return_value=True))
                    ),
                    redirect_stdout(io.StringIO()),
                    redirect_stderr(io.StringIO()),
                    self.assertRaises(exc_type),
                ):
                    if stage == "post_check":
                        with mock.patch.object(mod, "check_venv", extra["check_venv"]):
                            mod._run_locked_setup(SimpleNamespace(force=True))
                    else:
                        mod._run_locked_setup(SimpleNamespace(force=True))

                self.assertEqual(
                    (venv_dir / "sentinel.txt").read_text(encoding="utf-8"),
                    f"original-before-{stage}",
                )
                self.assertEqual(list(case_cache.glob("*.backup.*")), [])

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

        self.assertEqual(
            (self.venv_dir / "sentinel.txt").read_text(encoding="utf-8"),
            "preexisting-broken-venv",
        )

    def test_report_error_failure_does_not_double_restore_original_venv(self) -> None:
        for stage, exc_type in (
            ("create", KeyboardInterrupt),
            ("create", BrokenPipeError),
            ("install", KeyboardInterrupt),
            ("post_check", OSError),
        ):
            with self.subTest(stage=stage, exc_type=exc_type.__name__):
                mod = _load_setup_env()
                case_cache = self.root / f"double-{stage}-{exc_type.__name__}"
                case_cache.mkdir()
                venv_dir = case_cache / ".venv"
                cache_dir = case_cache / "skills" / "anolisa-guide" / "reference"
                _make_fake_venv(venv_dir, "original-single-restore")
                real_restore = mod._restore_or_cleanup_failed_venv
                calls = 0

                def counting_restore(
                    *args: object, real_restore: object = real_restore, **kwargs: object
                ) -> None:
                    nonlocal calls
                    calls += 1
                    real_restore(*args, **kwargs)  # type: ignore[operator]

                extra = {}
                if stage == "create":
                    extra["create_venv"] = mock.Mock(return_value=False)
                elif stage == "install":
                    extra["create_venv"] = mock.Mock(return_value=True)
                    extra["install_dependencies"] = mock.Mock(return_value=False)
                else:
                    extra["create_venv"] = mock.Mock(return_value=True)
                    extra["install_dependencies"] = mock.Mock(return_value=True)
                    extra["check_venv"] = mock.Mock(side_effect=[False, False])

                with (
                    mock.patch.object(mod, "USER_CACHE_DIR", case_cache),
                    mock.patch.object(mod, "VENV_DIR", venv_dir),
                    mock.patch.object(mod, "CACHE_DIR", cache_dir),
                    mock.patch.object(mod, "create_venv", extra["create_venv"]),
                    mock.patch.object(
                        mod,
                        "install_dependencies",
                        extra.get("install_dependencies", mock.Mock(return_value=True)),
                    ),
                    mock.patch.object(
                        mod, "_restore_or_cleanup_failed_venv", side_effect=counting_restore
                    ),
                    mock.patch.object(
                        mod, "_report_error", side_effect=exc_type("stderr failure")
                    ),
                    redirect_stdout(io.StringIO()),
                    redirect_stderr(io.StringIO()),
                    self.assertRaises(exc_type),
                ):
                    if stage == "post_check":
                        with mock.patch.object(mod, "check_venv", extra["check_venv"]):
                            mod._run_locked_setup(SimpleNamespace(force=True))
                    else:
                        mod._run_locked_setup(SimpleNamespace(force=True))

                self.assertEqual(calls, 1)
                self.assertTrue(venv_dir.is_dir())
                self.assertEqual(
                    (venv_dir / "sentinel.txt").read_text(encoding="utf-8"),
                    "original-single-restore",
                )
                self.assertEqual(list(case_cache.glob("*.backup.*")), [])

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

    def test_acquire_dir_lock_closes_fd_on_base_exception_without_masking(self) -> None:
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

    def test_inherited_dir_lock_matches_accepts_only_ascii_digits(self) -> None:
        mod = _load_setup_env()
        for bad_fd in ("", "   ", "８０", "٠", "²", "-1", "abc", "1_0"):
            with (
                self.subTest(bad_fd=bad_fd),
                mock.patch.dict(os.environ, {mod.INHERITED_LOCK_FD_ENV: bad_fd}),
                mock.patch.object(mod.os, "fstat") as fstat_mock,
            ):
                self.assertFalse(mod.inherited_dir_lock_matches(self.user_cache))
                fstat_mock.assert_not_called()

        fake_stat = SimpleNamespace(st_dev=11, st_ino=22)
        with (
            mock.patch.dict(os.environ, {mod.INHERITED_LOCK_FD_ENV: " 9 "}),
            mock.patch.object(mod.os, "fstat", return_value=fake_stat),
            mock.patch.object(mod.os, "lstat", return_value=fake_stat),
        ):
            self.assertTrue(mod.inherited_dir_lock_matches(self.user_cache))

    def test_link_detection_falls_back_to_reparse_tag_without_is_junction(self) -> None:
        mod = _load_setup_env()

        class FakePath:
            def is_symlink(self) -> bool:
                return False

        junction_stat = types.SimpleNamespace(
            st_reparse_tag=getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
        )
        with (
            mock.patch.object(mod.os, "name", "nt"),
            mock.patch.object(mod.os, "lstat", return_value=junction_stat),
        ):
            self.assertTrue(mod._is_link_or_junction(FakePath()))
        with (
            mock.patch.object(mod.os, "name", "nt"),
            mock.patch.object(
                mod.os, "lstat", return_value=types.SimpleNamespace(st_reparse_tag=0)
            ),
        ):
            self.assertFalse(mod._is_link_or_junction(FakePath()))

    @unittest.skipUnless(os.name == "nt", "Windows NTFS junction test")
    def test_windows_ntfs_junction_safety(self) -> None:
        mod = _load_setup_env()
        target = self.root / "real-target"
        target.mkdir()
        keep = target / "keep.txt"
        keep.write_text("preserve-me", encoding="utf-8")

        # 1. _inspect_dir_path + _stage_existing_venv_backup on live junction
        junction = self.user_cache / ".venv"
        _create_junction(self, junction, target)
        unsafe, err = mod._inspect_dir_path(junction)
        self.assertTrue(unsafe)
        self.assertIsNone(err)
        self.assertIsNone(mod._stage_existing_venv_backup(junction))
        self.assertFalse(junction.exists())
        self.assertEqual(keep.read_text(encoding="utf-8"), "preserve-me")

        # 2. _remove_venv_entry on live and dangling junctions
        live_junc = self.user_cache / "live-junc"
        _create_junction(self, live_junc, target)
        mod._remove_venv_entry(live_junc)
        self.assertFalse(live_junc.exists())
        self.assertEqual(keep.read_text(encoding="utf-8"), "preserve-me")

        ephemeral = self.root / "ephemeral-target"
        ephemeral.mkdir()
        dangling_junc = self.user_cache / "dangling-junc"
        _create_junction(self, dangling_junc, ephemeral)
        ephemeral.rmdir()
        mod._remove_venv_entry(dangling_junc)
        self.assertFalse(dangling_junc.exists())

        # 3. _stage_existing_venv_backup refuses junction at backup_dir
        _make_fake_venv(self.venv_dir, "real-venv")
        backup_dir = self.user_cache / f".{self.venv_dir.name}.backup.{os.getpid()}"
        _create_junction(self, backup_dir, target)
        with self.assertRaisesRegex(OSError, "symlinked backup"):
            mod._stage_existing_venv_backup(self.venv_dir)
        backup_dir.unlink()
        self.assertEqual(keep.read_text(encoding="utf-8"), "preserve-me")

        # 4. _probe_unsafe_venv_subdirs rejects lib64 and lib junctions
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

    def test_restore_restores_backup_after_partial_venv_cleanup_raises(self) -> None:
        mod = _load_setup_env()
        _make_fake_venv(self.venv_dir, "backup-venv")
        backup_dir = mod._stage_existing_venv_backup(self.venv_dir)
        self.assertIsNotNone(backup_dir)
        self.venv_dir.mkdir(parents=True)

        def remove_then_fail(path: Path) -> None:
            path.rmdir()
            raise PermissionError(13, "denied", str(path))

        with mock.patch.object(mod, "_remove_venv_entry", side_effect=remove_then_fail):
            mod._restore_or_cleanup_failed_venv(
                self.venv_dir, backup_dir, clean_partial=True
            )

        self.assertFalse(backup_dir.exists())
        self.assertEqual(
            (self.venv_dir / "sentinel.txt").read_text(encoding="utf-8"),
            "backup-venv",
        )

    def test_restore_keeps_backup_when_partial_venv_cannot_be_cleared(self) -> None:
        mod = _load_setup_env()
        _make_fake_venv(self.venv_dir, "backup-venv")
        backup_dir = mod._stage_existing_venv_backup(self.venv_dir)
        self.assertIsNotNone(backup_dir)
        self.venv_dir.mkdir(parents=True)
        (self.venv_dir / "partial.txt").write_text("partial", encoding="utf-8")

        with mock.patch.object(
            mod, "_remove_venv_entry", side_effect=PermissionError(13, "denied")
        ):
            mod._restore_or_cleanup_failed_venv(
                self.venv_dir, backup_dir, clean_partial=True
            )

        self.assertTrue(backup_dir.exists())
        self.assertEqual(
            (backup_dir / "sentinel.txt").read_text(encoding="utf-8"),
            "backup-venv",
        )

    def test_release_dir_lock_ignores_flock_and_close_oserror(self) -> None:
        mod = _load_setup_env()
        closed: list[int] = []
        fake_fcntl = SimpleNamespace(
            LOCK_UN=8,
            flock=mock.Mock(side_effect=OSError("unlock failed")),
        )
        with (
            mock.patch.object(mod, "fcntl", fake_fcntl),
            mock.patch.object(mod.os, "close", side_effect=closed.append),
        ):
            mod.release_dir_lock(41)
        self.assertEqual(closed, [41])

        with (
            mock.patch.object(mod, "fcntl", fake_fcntl),
            mock.patch.object(mod.os, "close", side_effect=OSError("bad fd")),
        ):
            mod.release_dir_lock(42)

    def test_acquire_dir_lock_moves_low_fd_above_stdio(self) -> None:
        mod = _load_setup_env()
        flocked: list[int] = []
        closed: list[int] = []
        fake_fcntl = SimpleNamespace(
            LOCK_EX=2,
            LOCK_NB=4,
            F_DUPFD=0,
            F_DUPFD_CLOEXEC=1030,
            fcntl=mock.Mock(return_value=7),
            flock=mock.Mock(side_effect=lambda fd, op: flocked.append(fd)),
        )
        with (
            mock.patch.object(mod, "fcntl", fake_fcntl),
            mock.patch.object(mod.os, "open", return_value=0),
            mock.patch.object(mod.os, "close", side_effect=closed.append),
        ):
            fd, waited = mod.acquire_dir_lock(self.user_cache, timeout=0.1)
        self.assertEqual(fd, 7)
        self.assertFalse(waited)
        fake_fcntl.fcntl.assert_called_once_with(0, 1030, 3)
        self.assertEqual(closed, [0])
        self.assertEqual(flocked, [7])

    def test_subprocess_helpers_use_devnull_stdin(self) -> None:
        mod = _load_setup_env()
        _make_fake_venv(self.venv_dir)
        ok = subprocess.CompletedProcess(args=[], returncode=0, stdout=b"", stderr=b"")
        with (
            mock.patch.object(mod, "USER_CACHE_DIR", self.user_cache),
            mock.patch.object(mod, "VENV_DIR", self.venv_dir),
            mock.patch.object(mod, "CACHE_DIR", self.cache_dir),
            mock.patch.object(mod.subprocess, "run", return_value=ok) as run_mock,
        ):
            self.assertTrue(mod.check_venv())
            self.assertTrue(mod.create_venv())
            self.assertTrue(mod.install_dependencies())
        self.assertEqual(run_mock.call_count, 3)
        for call in run_mock.call_args_list:
            self.assertEqual(call.kwargs.get("stdin"), subprocess.DEVNULL)

    @unittest.skipUnless(os.name == "posix", "POSIX fd semantics required")
    def test_acquire_dir_lock_with_closed_stdin_returns_fd_above_stdio(self) -> None:
        code = (
            "import importlib.util, os, pathlib, sys\n"
            "os.close(0)\n"
            "spec = importlib.util.spec_from_file_location('se', sys.argv[1])\n"
            "mod = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(mod)\n"
            "fd, _ = mod.acquire_dir_lock(pathlib.Path(sys.argv[2]), timeout=1.0)\n"
            "try:\n"
            "    print(fd)\n"
            "finally:\n"
            "    mod.release_dir_lock(fd)\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code, str(SCRIPT), str(self.user_cache)],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        lock_fd = int(proc.stdout.strip())
        self.assertGreaterEqual(lock_fd, 3)


if __name__ == "__main__":
    unittest.main()
