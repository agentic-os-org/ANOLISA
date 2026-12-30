#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Regression tests for clearing broken anolisa-guide virtualenvs on recreate."""

import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

# Must precede the local import so test discovery never creates __pycache__ in
# the tracked skill tree.
sys.dont_write_bytecode = True

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "others" / "anolisa-guide" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import setup_env


class TestAnolisaGuideVenvClear(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name)
        self.base_dir = self.root / "anolisa"
        self.venv_dir = self.base_dir / ".venv"
        self.cache_dir = self.base_dir / "skills" / "anolisa-guide" / "reference"

    def _seed_broken_venv(self, *, with_lib64_link: bool = False) -> Path:
        bin_dir = self.venv_dir / "bin"
        bin_dir.mkdir(parents=True)
        dangling_python = bin_dir / "python"
        dangling_python.symlink_to(self.root / "removed-python-interpreter")
        (self.venv_dir / "stale.txt").write_text("stale artifact", encoding="utf-8")
        (self.venv_dir / "pyvenv.cfg").write_text(
            "home = /nonexistent/python/bin\ninclude-system-site-packages = false\n",
            encoding="utf-8",
        )
        if with_lib64_link:
            (self.venv_dir / "lib").mkdir()
            os.symlink("lib", str(self.venv_dir / "lib64"))
        return dangling_python

    def test_create_venv_rebuilds_dangling_python_symlink_and_stale_state(self) -> None:
        venv_python = self._seed_broken_venv()
        self.assertTrue(venv_python.is_symlink() and not venv_python.exists())
        with mock.patch.object(setup_env, "USER_CACHE_DIR", self.base_dir), mock.patch.object(setup_env, "VENV_DIR", self.venv_dir), mock.patch.object(setup_env, "CACHE_DIR", self.cache_dir):
            self.assertTrue(setup_env.create_venv())
        self.assertTrue(venv_python.exists(), "dangling bin/python symlink was not replaced")
        self.assertFalse((self.venv_dir / "stale.txt").exists(), "stale venv file remained")
        probe = subprocess.run([str(venv_python), "-c", "import sys; print(sys.executable)"], capture_output=True, text=True, timeout=10)
        self.assertEqual(probe.returncode, 0, probe.stderr)

    def test_create_venv_allows_linux_relative_lib64_symlink_during_recovery(self) -> None:
        venv_python = self._seed_broken_venv(with_lib64_link=True)
        with mock.patch.object(setup_env, "USER_CACHE_DIR", self.base_dir), mock.patch.object(setup_env, "VENV_DIR", self.venv_dir), mock.patch.object(setup_env, "CACHE_DIR", self.cache_dir):
            self.assertTrue(setup_env.create_venv())
        self.assertTrue(venv_python.exists())
        self.assertFalse((self.venv_dir / "stale.txt").exists())

    def test_create_venv_allows_dangling_relative_lib64_when_lib_missing(self) -> None:
        venv_python = self._seed_broken_venv()
        os.symlink("lib", str(self.venv_dir / "lib64"))
        with mock.patch.object(setup_env, "USER_CACHE_DIR", self.base_dir), mock.patch.object(setup_env, "VENV_DIR", self.venv_dir), mock.patch.object(setup_env, "CACHE_DIR", self.cache_dir):
            self.assertTrue(setup_env.create_venv())
        self.assertTrue(venv_python.exists())

    def test_failed_dependency_install_restores_environment_after_recreation(self) -> None:
        venv_python = self._seed_broken_venv()
        original_target = os.readlink(venv_python)
        marker = self.venv_dir / "stale.txt"

        def fail_install() -> bool:
            # Exercise the real venv command, including removal of stale files.
            self.assertTrue(venv_python.is_file())
            self.assertFalse(marker.exists())
            return False

        with (
            mock.patch.object(setup_env, "USER_CACHE_DIR", self.base_dir),
            mock.patch.object(setup_env, "VENV_DIR", self.venv_dir),
            mock.patch.object(setup_env, "CACHE_DIR", self.cache_dir),
            mock.patch.object(setup_env, "install_dependencies", side_effect=fail_install) as install,
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit) as result,
        ):
            setup_env.main([])
        self.assertEqual(result.exception.code, 1)
        install.assert_called_once_with()
        self.assertEqual(marker.read_text(encoding="utf-8"), "stale artifact")
        self.assertEqual(os.readlink(venv_python), original_target)
        self.assertEqual(list(self.base_dir.glob("*.backup.*")), [])

    def test_rebuild_from_the_managed_interpreter(self) -> None:
        home = self.root / "guide home"
        venv = home / ".cache" / "anolisa" / ".venv"
        subprocess.run(
            [sys.executable, "-m", "venv", "--without-pip", str(venv)],
            check=True, capture_output=True, timeout=30,
        )
        # Use the actual running interpreter and backup rename. Supply the
        # three imports locally so no dependency download is needed.
        script = """
import sys
sys.path.insert(0, sys.argv[1])
import setup_env

def install_offline():
    site = next(setup_env.VENV_DIR.glob("lib/python*/site-packages"))
    (site / "requests.py").write_text("get = HTTPError = object")
    (site / "bs4.py").write_text("BeautifulSoup = object")
    (site / "markdownify.py").write_text("markdownify = object\\nclass MarkdownConverter: convert_hN = object")
    return True

setup_env.install_dependencies = install_offline
setup_env.main(sys.argv[2:])
"""
        for args in ([], ["--force"]):
            with self.subTest(args=args):
                marker = venv / "old-environment"
                marker.touch()
                result = subprocess.run(
                    [str(venv / "bin/python"), "-I", "-B", "-c", script, str(SCRIPTS_DIR), *args],
                    env={**os.environ, "HOME": str(home)}, timeout=90,
                    capture_output=True, text=True,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertFalse(marker.exists())
                self.assertTrue((venv / "bin/python").is_file())
                self.assertEqual(list(venv.parent.glob("*.backup.*")), [])

    def test_repair_does_not_overwrite_a_previous_backup(self) -> None:
        venv_python = self._seed_broken_venv()
        backup = self.base_dir / f".{self.venv_dir.name}.backup.{os.getpid()}"
        backup.mkdir()
        (backup / "keep").write_bytes(b"previous")
        with (
            mock.patch.object(setup_env, "USER_CACHE_DIR", self.base_dir),
            mock.patch.object(setup_env, "VENV_DIR", self.venv_dir),
            mock.patch.object(setup_env, "CACHE_DIR", self.cache_dir),
            mock.patch.object(setup_env, "create_venv") as create,
        ):
            for args in ([], ["--force"]):
                with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()) as errors:
                    with self.assertRaises(SystemExit) as result:
                        setup_env.main(args)
                    self.assertEqual(result.exception.code, 1)
                    create.assert_not_called()
                    self.assertTrue(venv_python.is_symlink())
                    self.assertEqual((backup / "keep").read_bytes(), b"previous")
                    self.assertIn(str(backup), errors.getvalue())

    def test_main_recovers_broken_venv_without_force_flag(self) -> None:
        venv_python, out, real_run = self._seed_broken_venv(), io.StringIO(), subprocess.run

        def offline_run(cmd, *args, **kwargs):
            if cmd[:2] == [str(venv_python), "-c"] and "requests" in cmd[2]:
                return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")
            return real_run(cmd, *args, **kwargs)

        with contextlib.redirect_stdout(out), mock.patch.object(setup_env, "USER_CACHE_DIR", self.base_dir), mock.patch.object(setup_env, "VENV_DIR", self.venv_dir), mock.patch.object(setup_env, "CACHE_DIR", self.cache_dir), mock.patch.object(setup_env, "install_dependencies", return_value=True) as install_mock, mock.patch.object(setup_env.subprocess, "run", side_effect=offline_run), mock.patch.object(sys, "argv", ["setup_env.py"]):
            with self.assertRaises(SystemExit) as ctx:
                setup_env.main()
        self.assertEqual(ctx.exception.code, 0, out.getvalue())
        install_mock.assert_called_once_with()
        self.assertTrue(venv_python.exists())
        self.assertFalse((self.venv_dir / "stale.txt").exists())
        self.assertIn("[完成]", out.getvalue())

    def test_create_venv_rejects_unsafe_managed_subdirs_and_pyvenv_cfg(self) -> None:
        external_dir = self.root / "external_target"
        external_dir.mkdir()
        sentinel = external_dir / "keep.txt"
        sentinel.write_text("keep", encoding="utf-8")
        cases = ("bin", "lib", "include", "share", "Scripts", "lib64", "lib64_bad_lib", "bin_file", "cfg_link", "cfg_dir")
        for case in cases:
            with self.subTest(case=case):
                case_venv = self.root / f"case_{case}" / ".venv"
                case_venv.mkdir(parents=True)
                if case in ("bin", "lib", "include", "share", "Scripts", "lib64"):
                    (case_venv / case).symlink_to(external_dir)
                elif case == "lib64_bad_lib":
                    (case_venv / "lib").symlink_to(external_dir)
                    os.symlink("lib", str(case_venv / "lib64"))
                elif case == "bin_file":
                    (case_venv / "bin").write_text("not a directory", encoding="utf-8")
                elif case == "cfg_link":
                    (case_venv / "pyvenv.cfg").symlink_to(sentinel)
                elif case == "cfg_dir":
                    (case_venv / "pyvenv.cfg").mkdir()
                with mock.patch.object(setup_env, "USER_CACHE_DIR", case_venv.parent), mock.patch.object(setup_env, "VENV_DIR", case_venv), mock.patch.object(setup_env, "CACHE_DIR", case_venv.parent / "cache"), mock.patch.object(setup_env.subprocess, "run") as run_mock:
                    self.assertFalse(setup_env.create_venv())
                    run_mock.assert_not_called()
        self.assertTrue(sentinel.exists())


if __name__ == "__main__":
    unittest.main()
