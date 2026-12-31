#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Regression tests for OSError handling in setup_env.py stat and cleanup paths.

Covers mocked EACCES/EIO/ENAMETOOLONG on Path stat probes, real kernel ENAMETOOLONG
CLI behavior, and real non-root POSIX 0o000 ~/.cache CLI runs.
"""

from __future__ import annotations

import contextlib, errno, io, os, subprocess, sys, tempfile, unittest
from pathlib import Path
from typing import Callable, Sequence, Tuple
from unittest import mock

# Must precede importing setup_env so test discovery writes no .pyc into tracked skill dirs.
sys.dont_write_bytecode = True
SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "others" / "anolisa-guide" / "scripts"
SCRIPT_PATH = SCRIPTS_DIR / "setup_env.py"
if str(SCRIPTS_DIR) not in sys.path: sys.path.insert(0, str(SCRIPTS_DIR))

import setup_env

_EACCES = lambda p: PermissionError(errno.EACCES, "Permission denied", str(p))
_EIO = lambda p: OSError(errno.EIO, "Input/output error", str(p))
_ENAMETOOLONG = lambda p: OSError(errno.ENAMETOOLONG, "File name too long", str(p))


def _raise_on_match(method: Callable[[Path], bool], predicate: Callable[[Path], bool], exc_factory: Callable[[Path], OSError]) -> Callable[[Path], bool]:
    def _wrapped(path_obj: Path) -> bool:
        if predicate(path_obj): raise exc_factory(path_obj)
        return method(path_obj)
    return _wrapped


class TestSetupEnvStatOSError(unittest.TestCase):
    """Verify setup_env.py stat helpers and CLI modes degrade cleanly on OSError."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name)
        self.user_cache_dir = self.root / ".cache" / "anolisa"
        self.cache_dir, self.venv_dir = self.user_cache_dir / "skills" / "anolisa-guide" / "reference", self.user_cache_dir / ".venv"
        self.venv_python = self.venv_dir / "bin" / "python"
        (self.venv_dir / "bin").mkdir(parents=True); self.cache_dir.mkdir(parents=True)
        self.venv_python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (self.venv_dir / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")

    def _run_main(self, argv: Sequence[str], extra_patches: Sequence[object] = ()) -> Tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.ExitStack() as stack:
            for cm in (contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch.object(setup_env, "USER_CACHE_DIR", self.user_cache_dir), mock.patch.object(setup_env, "CACHE_DIR", self.cache_dir), mock.patch.object(setup_env, "VENV_DIR", self.venv_dir), *extra_patches):
                stack.enter_context(cm)
            with self.assertRaises(SystemExit) as ctx: setup_env.main(argv)
        return int(ctx.exception.code), out.getvalue(), err.getvalue()

    def test_stat_safety_helpers_fail_closed_on_permission_eio_and_enametoolong(self) -> None:
        for attr, target, err_fn in (("is_symlink", self.venv_dir.parent, _EACCES), ("is_dir", self.venv_dir, _EIO), ("is_symlink", self.venv_dir / "bin", _ENAMETOOLONG)):
            with self.subTest(helper="_has_safe_venv_dirs", attr=attr, target=target.name), mock.patch.object(setup_env, "VENV_DIR", self.venv_dir), mock.patch.object(Path, attr, _raise_on_match(getattr(Path, attr), lambda p, t=target: p == t, err_fn)):
                self.assertFalse(setup_env._has_safe_venv_dirs())
        for attr, target, err_fn in (("is_symlink", self.venv_dir / "bin", _EACCES), ("exists", self.venv_dir / "lib", _EIO), ("is_dir", self.venv_dir / "pyvenv.cfg", _EACCES)):
            with self.subTest(helper="_has_unsafe_venv_subdirs", attr=attr, target=target.name), mock.patch.object(Path, attr, _raise_on_match(getattr(Path, attr), lambda p, t=target: p == t, err_fn)):
                self.assertTrue(setup_env._has_unsafe_venv_subdirs(self.venv_dir))
        for attr, target, err_fn in (("is_symlink", self.cache_dir, _EACCES), ("exists", self.user_cache_dir / "skills", _ENAMETOOLONG), ("is_dir", self.user_cache_dir, _EIO)):
            with self.subTest(helper="_has_unsafe_cache_path", attr=attr, target=target.name), mock.patch.object(Path, attr, _raise_on_match(getattr(Path, attr), lambda p, t=target: p == t, err_fn)):
                self.assertTrue(setup_env._has_unsafe_cache_path(self.cache_dir, self.user_cache_dir))

    def test_check_create_and_install_return_false_without_subprocess_on_stat_oserror(self) -> None:
        for attr, target, err_fn in (("is_symlink", self.venv_dir.parent, _EACCES), ("is_dir", self.venv_dir / "bin", _EIO), ("exists", self.venv_python, _EACCES)):
            with self.subTest(stage="check_and_install", attr=attr, target=target.name), mock.patch.object(setup_env, "VENV_DIR", self.venv_dir), mock.patch.object(Path, attr, _raise_on_match(getattr(Path, attr), lambda p, t=target: p == t, err_fn)), mock.patch.object(setup_env.subprocess, "run") as run_mock:
                self.assertEqual((setup_env.check_venv(), setup_env.install_dependencies()), (False, False))
                run_mock.assert_not_called()
        for attr, target, err_fn in (("is_symlink", self.venv_dir.parent, _EACCES), ("is_dir", self.venv_dir, _EIO), ("exists", self.cache_dir, _ENAMETOOLONG), ("is_symlink", self.venv_dir / "bin", _EACCES)):
            with self.subTest(stage="create_venv", attr=attr, target=target.name), mock.patch.object(setup_env, "USER_CACHE_DIR", self.user_cache_dir), mock.patch.object(setup_env, "CACHE_DIR", self.cache_dir), mock.patch.object(setup_env, "VENV_DIR", self.venv_dir), mock.patch.object(Path, attr, _raise_on_match(getattr(Path, attr), lambda p, t=target: p == t, err_fn)), mock.patch.object(setup_env.subprocess, "run") as run_mock:
                self.assertFalse(setup_env.create_venv())
                run_mock.assert_not_called()

    def test_main_check_default_and_force_handle_stat_and_rmtree_permission_errors(self) -> None:
        deny_tree = _raise_on_match(Path.is_symlink, lambda p: str(p).startswith(str(self.user_cache_dir)), _EACCES)
        self.assertEqual(self._run_main(["--check"], [mock.patch.object(Path, "is_symlink", deny_tree)]), (1, "NOT_READY\n", ""))
        code, _, stderr_text = self._run_main([], [mock.patch.object(Path, "is_symlink", deny_tree)])
        self.assertEqual((code, "Traceback" in stderr_text, f"[失败] 无法访问虚拟环境父目录: {self.user_cache_dir}" in stderr_text), (1, False, True), stderr_text)
        for label, extra in (("venv_stat", mock.patch.object(Path, "is_symlink", _raise_on_match(Path.is_symlink, lambda p: p == self.venv_dir, _EACCES))), ("stage_replace", mock.patch.object(setup_env.os, "replace", side_effect=_EACCES(self.venv_dir)))):
            with self.subTest(force_case=label):
                code, _, stderr_text = self._run_main(["--force"], [mock.patch.object(setup_env, "acquire_dir_lock", return_value=(-1, False)), extra])
                self.assertEqual((code, "[失败] 无法清理旧虚拟环境:" in stderr_text), (1, True), stderr_text)

    def test_force_stops_before_staging_when_cache_lookup_fails(self) -> None:
        self.cache_dir = self.user_cache_dir / "missing"
        lookup = _raise_on_match(Path.lstat, lambda path: path == self.cache_dir, _EIO)
        with (
            mock.patch.object(Path, "lstat", lookup),
            mock.patch.object(setup_env, "_stage_existing_venv_backup") as stage,
            mock.patch.object(setup_env, "check_venv", return_value=True),
        ):
            code, _, error = self._run_main(["--force"])
        stage.assert_not_called()
        self.assertEqual(code, 1)
        self.assertIn("缓存路径不安全", error)

    def test_real_kernel_enametoolong_and_posix_unsearchable_home_cache_dir(self) -> None:
        oversized = self.root / ("a" * 300)
        self.user_cache_dir, self.cache_dir, self.venv_dir = oversized, oversized / "skills" / "anolisa-guide" / "reference", oversized / ".venv"
        self.assertTrue(setup_env._has_unsafe_cache_path(self.cache_dir, oversized))
        self.assertEqual(self._run_main(["--check"]), (1, "NOT_READY\n", ""))
        code, _, stderr_text = self._run_main([])
        self.assertEqual((code, "[失败]" in stderr_text, "Traceback" in stderr_text), (1, True, False), stderr_text)
        if os.name != "posix" or (hasattr(os, "geteuid") and os.geteuid() == 0):
            return
        fake_home, cache_root = self.root / "locked-home", self.root / "locked-home" / ".cache"
        (cache_root / "anolisa" / ".venv" / "bin").mkdir(parents=True); (cache_root / "anolisa" / "skills" / "anolisa-guide" / "reference").mkdir(parents=True)
        (cache_root / "anolisa" / ".venv" / "bin" / "python").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.addCleanup(lambda: cache_root.chmod(0o700)); cache_root.chmod(0o000)
        env = {"HOME": str(fake_home), "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONDONTWRITEBYTECODE": "1"}
        check_res = subprocess.run([sys.executable, "-I", "-B", str(SCRIPT_PATH), "--check"], capture_output=True, text=True, timeout=15, env=env)
        self.assertEqual((check_res.returncode, check_res.stdout.strip(), "Traceback" in check_res.stderr), (1, "NOT_READY", False))
        for flags in ([], ["--force"]):
            res = subprocess.run([sys.executable, "-I", "-B", str(SCRIPT_PATH)] + flags, capture_output=True, text=True, timeout=15, env=env)
            self.assertEqual((res.returncode, "[失败]" in res.stderr, "Traceback" in res.stderr), (1, True, False), res.stderr)


if __name__ == "__main__": unittest.main(verbosity=2)
