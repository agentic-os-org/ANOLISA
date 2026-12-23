#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Regression tests for anolisa-guide/scripts/setup_env.py."""

import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

# Must precede the local import below so importing setup_env does not create a
# __pycache__ directory inside the skill tree (which breaks test_raw_packaging).
sys.dont_write_bytecode = True

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "others" / "anolisa-guide" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import setup_env


class TestSetupEnvSymlinkSafety(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name)

    def test_check_venv_rejects_symlinked_venv_dir_without_running_python(self):
        target_dir = self.root / "real_target"
        (target_dir / "bin").mkdir(parents=True)
        fake_python = target_dir / "bin" / "python"
        fake_python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        venv_link = self.root / "venv_link"
        venv_link.symlink_to(target_dir)

        with (
            mock.patch.object(setup_env, "VENV_DIR", venv_link),
            mock.patch.object(setup_env.subprocess, "run") as run_mock,
        ):
            self.assertFalse(setup_env.check_venv())

        run_mock.assert_not_called()

    def test_create_venv_rejects_symlink_target_and_dangling_symlink(self):
        target_dir = self.root / "real_target"
        target_dir.mkdir()
        dir_link = self.root / "venv_dir_link"
        dir_link.symlink_to(target_dir)
        dangling_link = self.root / "venv_dangling_link"
        dangling_link.symlink_to(self.root / "missing_target")

        for link in (dir_link, dangling_link):
            with (
                mock.patch.object(setup_env, "VENV_DIR", link),
                mock.patch.object(setup_env, "CACHE_DIR", self.root / "cache"),
                mock.patch.object(setup_env.subprocess, "run") as run_mock,
            ):
                self.assertFalse(setup_env.create_venv())
            run_mock.assert_not_called()

        self.assertEqual(list(target_dir.iterdir()), [])

    def test_create_venv_rejects_regular_file_at_venv_dir(self):
        blocker = self.root / "venv_file"
        blocker.write_text("not a directory", encoding="utf-8")

        with (
            mock.patch.object(setup_env, "VENV_DIR", blocker),
            mock.patch.object(setup_env, "CACHE_DIR", self.root / "cache"),
            mock.patch.object(setup_env.subprocess, "run") as run_mock,
        ):
            self.assertFalse(setup_env.create_venv())

        run_mock.assert_not_called()

    def test_install_dependencies_rejects_symlinked_venv_dir(self):
        target_dir = self.root / "real_target"
        (target_dir / "bin").mkdir(parents=True)
        (target_dir / "bin" / "python").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (target_dir / "bin" / "pip").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        venv_link = self.root / "venv_link"
        venv_link.symlink_to(target_dir)

        with (
            mock.patch.object(setup_env, "VENV_DIR", venv_link),
            mock.patch.object(setup_env.subprocess, "run") as run_mock,
        ):
            self.assertFalse(setup_env.install_dependencies())

        run_mock.assert_not_called()


class TestSetupEnvSubprocessResilience(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name)
        self.venv_dir = self.root / "isolated" / ".venv"
        self.cache_dir = self.root / "cache" / "reference"

    def test_create_venv_creates_venv_parent_and_sets_timeout(self):
        ok = subprocess.CompletedProcess(args=[], returncode=0, stdout=b"", stderr=b"")

        with (
            mock.patch.object(setup_env, "VENV_DIR", self.venv_dir),
            mock.patch.object(setup_env, "CACHE_DIR", self.cache_dir),
            mock.patch.object(setup_env.subprocess, "run", return_value=ok) as run_mock,
        ):
            self.assertTrue(setup_env.create_venv())

        self.assertTrue(self.venv_dir.parent.is_dir())
        self.assertTrue(self.cache_dir.is_dir())
        run_mock.assert_called_once()
        _, kwargs = run_mock.call_args
        self.assertIsNotNone(kwargs.get("timeout"))
        self.assertGreater(kwargs["timeout"], 0)

    def test_create_venv_returns_false_on_timeout_and_oserror(self):
        for exc in (
            subprocess.TimeoutExpired(cmd=["python3", "-m", "venv"], timeout=60),
            OSError("spawn failed"),
        ):
            with (
                mock.patch.object(setup_env, "VENV_DIR", self.venv_dir),
                mock.patch.object(setup_env, "CACHE_DIR", self.cache_dir),
                mock.patch.object(setup_env.subprocess, "run", side_effect=exc),
            ):
                self.assertFalse(setup_env.create_venv())

    def test_install_dependencies_uses_python_m_pip_instead_of_pip_script(self):
        (self.venv_dir / "bin").mkdir(parents=True)
        venv_python = self.venv_dir / "bin" / "python"
        venv_python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        ok = subprocess.CompletedProcess(args=[], returncode=0, stdout=b"", stderr=b"")

        with (
            mock.patch.object(setup_env, "VENV_DIR", self.venv_dir),
            mock.patch.object(setup_env.subprocess, "run", return_value=ok) as run_mock,
        ):
            self.assertTrue(setup_env.install_dependencies())

        run_mock.assert_called_once()
        cmd = run_mock.call_args[0][0]
        self.assertEqual(
            cmd[:5],
            [str(venv_python), "-m", "pip", "install", "--quiet"],
        )
        self.assertIn("--disable-pip-version-check", cmd)
        for dep in setup_env.DEPENDENCIES:
            self.assertIn(dep, cmd)

    def test_check_and_install_pass_isolated_cwd_and_sanitized_env(self):
        (self.venv_dir / "bin").mkdir(parents=True)
        (self.venv_dir / "bin" / "python").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        ok = subprocess.CompletedProcess(args=[], returncode=0, stdout=b"", stderr=b"")
        polluted_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HTTPS_PROXY": "http://proxy.example.internal:8080",
            "PIP_INDEX_URL": "https://mirror.example.internal/simple", "PYTHONHOME": "/nonexistent/pythonhome",
            "PYTHONPATH": str(self.root / "shadow_modules"), "PIP_USER": "1", "PIP_TARGET": str(self.root / "pip_target"),
            "PIP_PREFIX": str(self.root / "pip_prefix"), "PIP_ROOT": str(self.root / "pip_root"), "PIP_DRY_RUN": "1", "PIP_NO_DEPS": "1",
            "PYTHONWARNINGS": "error", "PYTHONINSPECT": "1",
        }
        with mock.patch.dict(os.environ, polluted_env, clear=True), mock.patch.object(setup_env, "VENV_DIR", self.venv_dir), mock.patch.object(setup_env.subprocess, "run", return_value=ok) as run_mock:
            self.assertTrue(setup_env.check_venv())
            check_kwargs = run_mock.call_args.kwargs
            self.assertEqual(check_kwargs["cwd"], str(self.venv_dir))
            self.assertNotIn("PYTHONHOME", check_kwargs["env"])
            self.assertNotIn("PYTHONPATH", check_kwargs["env"])
            self.assertNotIn("PYTHONWARNINGS", check_kwargs["env"])
            self.assertNotIn("PYTHONINSPECT", check_kwargs["env"])
            self.assertEqual(check_kwargs["env"]["HTTPS_PROXY"], polluted_env["HTTPS_PROXY"])

            self.assertTrue(setup_env.install_dependencies())
            install_kwargs = run_mock.call_args.kwargs
            self.assertEqual(install_kwargs["cwd"], str(self.venv_dir))
            for key in ("PYTHONHOME", "PYTHONPATH", "PYTHONWARNINGS", "PYTHONINSPECT", "PIP_USER", "PIP_TARGET", "PIP_PREFIX", "PIP_ROOT", "PIP_DRY_RUN", "PIP_NO_DEPS"):
                self.assertNotIn(key, install_kwargs["env"])
            self.assertEqual(install_kwargs["env"]["HTTPS_PROXY"], polluted_env["HTTPS_PROXY"])
            self.assertEqual(install_kwargs["env"]["PIP_INDEX_URL"], polluted_env["PIP_INDEX_URL"])

    def test_install_dependencies_returns_false_on_timeout_and_oserror(self):
        (self.venv_dir / "bin").mkdir(parents=True)
        (self.venv_dir / "bin" / "python").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (self.venv_dir / "bin" / "pip").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

        for exc in (
            subprocess.TimeoutExpired(cmd=["python", "-m", "pip"], timeout=120),
            OSError("exec failed"),
        ):
            with (
                mock.patch.object(setup_env, "VENV_DIR", self.venv_dir),
                mock.patch.object(setup_env.subprocess, "run", side_effect=exc) as run_mock,
            ):
                self.assertFalse(setup_env.install_dependencies())
            run_mock.assert_called_once()

    def test_check_and_install_reject_symlinked_bin_dir(self):
        external_bin = self.root / "external_bin"
        external_bin.mkdir()
        (external_bin / "python").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.venv_dir.mkdir(parents=True)
        (self.venv_dir / "bin").symlink_to(external_bin)

        with (
            mock.patch.object(setup_env, "VENV_DIR", self.venv_dir),
            mock.patch.object(setup_env.subprocess, "run") as run_mock,
        ):
            self.assertFalse(setup_env.check_venv())
            self.assertFalse(setup_env.install_dependencies())
            run_mock.assert_not_called()

    def test_create_venv_rejects_symlinked_cache_dir(self):
        external_cache = self.root / "external_cache"
        external_cache.mkdir()
        cache_link = self.root / "cache_link"
        cache_link.symlink_to(external_cache)
        fresh_venv = self.root / "fresh_parent" / ".venv"

        with (
            mock.patch.object(setup_env, "VENV_DIR", fresh_venv),
            mock.patch.object(setup_env, "CACHE_DIR", cache_link),
            mock.patch.object(setup_env.subprocess, "run") as run_mock,
        ):
            self.assertFalse(setup_env.create_venv())
            run_mock.assert_not_called()

    def test_create_venv_rejects_symlinked_parent_dir(self):
        external_parent = self.root / "external_parent"
        external_parent.mkdir()
        parent_link = self.root / "parent_link"
        parent_link.symlink_to(external_parent)
        cache_dir = self.root / "cache_dir"

        with (
            mock.patch.object(setup_env, "VENV_DIR", parent_link / ".venv"),
            mock.patch.object(setup_env, "CACHE_DIR", cache_dir),
            mock.patch.object(setup_env.subprocess, "run") as run_mock,
        ):
            self.assertFalse(setup_env.create_venv())
            run_mock.assert_not_called()

    def test_check_and_install_reject_symlinked_parent_dir(self):
        external_parent = self.root / "external_parent"
        (external_parent / ".venv" / "bin").mkdir(parents=True)
        (external_parent / ".venv" / "bin" / "python").write_text(
            "#!/bin/sh\nexit 0\n", encoding="utf-8"
        )
        parent_link = self.root / "parent_link"
        parent_link.symlink_to(external_parent)

        with (
            mock.patch.object(setup_env, "VENV_DIR", parent_link / ".venv"),
            mock.patch.object(setup_env.subprocess, "run") as run_mock,
        ):
            self.assertFalse(setup_env.check_venv())
            self.assertFalse(setup_env.install_dependencies())
            run_mock.assert_not_called()

    def test_force_rejects_symlinked_parent_without_deleting_target(self):
        external_parent = self.root / "external_parent"
        target_venv = external_parent / ".venv"
        target_venv.mkdir(parents=True)
        sentinel = target_venv / "keep.txt"
        sentinel.write_text("keep", encoding="utf-8")
        parent_link = self.root / "parent_link"
        parent_link.symlink_to(external_parent)

        with (
            mock.patch.object(setup_env, "VENV_DIR", parent_link / ".venv"),
            mock.patch.object(setup_env, "CACHE_DIR", self.root / "cache_dir"),
            mock.patch.object(setup_env.subprocess, "run") as run_mock,
            mock.patch.object(sys, "argv", ["setup_env.py", "--force"]),
        ):
            with self.assertRaises(SystemExit) as ctx:
                setup_env.main()

        self.assertEqual(ctx.exception.code, 1)
        self.assertTrue(sentinel.exists())
        run_mock.assert_not_called()

    def test_create_venv_rejects_symlinked_cache_ancestor(self):
        base_dir = self.root / "anolisa"
        base_dir.mkdir()
        external_skills = self.root / "external_skills"
        external_skills.mkdir()
        (base_dir / "skills").symlink_to(external_skills)
        cache_dir = base_dir / "skills" / "anolisa-guide" / "reference"

        with (
            mock.patch.object(setup_env, "USER_CACHE_DIR", base_dir),
            mock.patch.object(setup_env, "VENV_DIR", base_dir / ".venv"),
            mock.patch.object(setup_env, "CACHE_DIR", cache_dir),
            mock.patch.object(setup_env.subprocess, "run") as run_mock,
        ):
            self.assertFalse(setup_env.create_venv())

        run_mock.assert_not_called()
        self.assertEqual(list(external_skills.iterdir()), [])


class TestSetupEnvFailureDiagnostics(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name)
        self.venv_dir = self.root / "anolisa" / ".venv"

    def _run_main_expect_exit(self, argv, patches):
        stdout_buf, stderr_buf = io.StringIO(), io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(contextlib.redirect_stdout(stdout_buf))
            stack.enter_context(contextlib.redirect_stderr(stderr_buf))
            stack.enter_context(mock.patch.object(sys, "argv", argv))
            for cm in patches:
                stack.enter_context(cm)
            with self.assertRaises(SystemExit) as exit_ctx:
                setup_env.main()
        return exit_ctx.exception.code, stdout_buf.getvalue(), stderr_buf.getvalue()

    def test_main_writes_parent_and_lock_failures_to_stderr(self):
        blocker = self.root / "blocked_parent"
        blocker.write_text("regular file", encoding="utf-8")
        cases = (
            ("unsafe_parent", blocker / ".venv", {}, "[失败] 虚拟环境父目录不安全"),
            ("lock_oserror", self.venv_dir, {"side_effect": OSError("lock denied")}, "[失败] 无法锁定或创建虚拟环境父目录: lock denied"),
            ("lock_timeout", self.venv_dir, {"return_value": (None, True)}, "[失败] 虚拟环境正被其他进程更新，等待超时"),
        )
        for label, target_venv, lock_kwargs, expected in cases:
            with self.subTest(case=label):
                patches = [mock.patch.object(setup_env, "VENV_DIR", target_venv), mock.patch.object(setup_env, "check_venv", return_value=False)]
                if lock_kwargs:
                    patches.append(mock.patch.object(setup_env, "acquire_dir_lock", **lock_kwargs))
                code, stdout_text, stderr_text = self._run_main_expect_exit(["setup_env.py"], patches)
                self.assertEqual(code, 1)
                self.assertIn(expected, stderr_text)
                self.assertNotIn("[失败]", stdout_text)

    def test_locked_setup_writes_create_install_verify_and_cleanup_errors_to_stderr(self):
        cases = (
            ("create_fail", False, True, [False, False], "[失败] 创建虚拟环境失败"),
            ("install_fail", True, False, [False, False], "[失败] 安装依赖失败"),
            ("verify_fail", True, True, [False, False, False], "[失败] 安装后无法导入虚拟环境依赖"),
        )
        for label, create_ok, install_ok, check_seq, expected in cases:
            with self.subTest(case=label):
                patches = [
                    mock.patch.object(setup_env, "VENV_DIR", self.venv_dir), mock.patch.object(setup_env, "acquire_dir_lock", return_value=(-1, False)),
                    mock.patch.object(setup_env, "check_venv", side_effect=check_seq), mock.patch.object(setup_env, "create_venv", return_value=create_ok),
                    mock.patch.object(setup_env, "install_dependencies", return_value=install_ok),
                ]
                code, stdout_text, stderr_text = self._run_main_expect_exit(["setup_env.py"], patches)
                self.assertEqual(code, 1)
                self.assertIn(expected, stderr_text)
                self.assertNotIn("[失败]", stdout_text)

        self.venv_dir.mkdir(parents=True, exist_ok=True)
        cleanup_patches = [
            mock.patch.object(setup_env, "VENV_DIR", self.venv_dir), mock.patch.object(setup_env, "acquire_dir_lock", return_value=(-1, False)),
            mock.patch.object(setup_env.os, "replace", side_effect=OSError("resource busy")),
        ]
        code, stdout_text, stderr_text = self._run_main_expect_exit(["setup_env.py", "--force"], cleanup_patches)
        self.assertEqual(code, 1)
        self.assertIn("[失败] 无法清理旧虚拟环境: resource busy", stderr_text)
        self.assertNotIn("[失败]", stdout_text)

    def test_main_and_force_cleanup_report_stat_permission_errors_to_stderr(self):
        real_symlink, real_exists = Path.is_symlink, Path.exists
        deny_parent = lambda p: (_ for _ in ()).throw(PermissionError(13, "Permission denied", str(p))) if p == self.venv_dir.parent else real_symlink(p)
        deny_venv = lambda p: (_ for _ in ()).throw(PermissionError(13, "Permission denied", str(p))) if p == self.venv_dir else real_exists(p)
        code, stdout_text, stderr_text = self._run_main_expect_exit(["setup_env.py"], [mock.patch.object(setup_env, "VENV_DIR", self.venv_dir), mock.patch.object(Path, "is_symlink", deny_parent)])
        self.assertEqual((code, "[失败]" in stdout_text), (1, False))
        self.assertIn(f"[失败] 无法访问虚拟环境父目录: {self.venv_dir.parent}", stderr_text)
        self.venv_dir.parent.mkdir(parents=True, exist_ok=True)
        code, stdout_text, stderr_text = self._run_main_expect_exit(["setup_env.py", "--force"], [mock.patch.object(setup_env, "VENV_DIR", self.venv_dir), mock.patch.object(setup_env, "acquire_dir_lock", return_value=(-1, False)), mock.patch.object(Path, "exists", deny_venv)])
        self.assertEqual((code, "[失败]" in stdout_text), (1, False))
        self.assertIn("[失败] 无法清理旧虚拟环境:", stderr_text)


class TestSetupEnvCheckForceCliContract(unittest.TestCase):
    """--check and --force together must be a usage error that touches nothing."""

    def _run_setup_cli(self, args, home):
        env = dict(os.environ)
        env["HOME"] = str(home)
        env.pop("PYTHONWARNINGS", None)
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPTS_DIR / "setup_env.py"), *args],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=60,
        )

    def test_conflict_leaves_an_existing_venv_directory_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            venv = home / ".cache" / "anolisa" / ".venv"
            venv.mkdir(parents=True)
            sentinel = venv / "sentinel.txt"
            sentinel.write_text("keep-me", encoding="utf-8")
            for args in (["--check", "--force"], ["--force", "--check"]):
                with self.subTest(args=args):
                    result = self._run_setup_cli(args, home)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn(
                        "--check and --force cannot be used together", result.stderr
                    )
                    self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep-me")
                    self.assertFalse((venv.parent / ".venv.lock").is_dir())

    def test_conflict_does_not_create_the_cache_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            result = self._run_setup_cli(["--check", "--force"], home)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertFalse((home / ".cache").exists())

    def test_conflict_usage_line_names_the_script(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self._run_setup_cli(["--force", "--check"], Path(tmp))
            self.assertEqual(result.returncode, 2)
            self.assertIn("usage:", result.stderr)
            self.assertIn("setup_env.py", result.stderr)
            self.assertEqual(result.stdout, "")

    def test_check_alone_in_an_empty_home_reports_not_ready(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            result = self._run_setup_cli(["--check"], home)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertEqual(result.stdout.strip(), "NOT_READY")
            self.assertFalse((home / ".cache").exists())

    def test_abbreviated_flags_follow_the_same_conflict_rule(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self._run_setup_cli(["--che", "--for"], Path(tmp))
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn("cannot be used together", result.stderr)


class TestSetupEnvCheckForceParserOrder(unittest.TestCase):
    """main() rejects the conflicting pair before any venv inspection."""

    def _call_main(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(setup_env, "check_venv") as check_mock, \
                mock.patch.object(setup_env, "create_venv") as create_mock, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                setup_env.main(argv)
                code = 0
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue(), check_mock, create_mock

    def test_conflict_exits_two_without_inspecting_the_venv(self):
        for argv in (["--check", "--force"], ["--force", "--check"]):
            with self.subTest(argv=argv):
                code, out, err, check_mock, create_mock = self._call_main(argv)
                self.assertEqual(code, 2, err)
                check_mock.assert_not_called()
                create_mock.assert_not_called()
                self.assertEqual(out, "")
                self.assertIn("--check and --force cannot be used together", err)

    def test_check_alone_still_inspects_the_venv_once(self):
        code, out, err, check_mock, create_mock = self._call_main(["--check"])
        self.assertIn(code, (0, 1), err)
        check_mock.assert_called_once()
        create_mock.assert_not_called()
        self.assertNotIn("cannot be used together", err)

    def test_conflict_error_is_an_argparse_usage_error(self):
        code, _out, err, _c, _v = self._call_main(["--check", "--force"])
        self.assertEqual(code, 2)
        self.assertIn(": error: --check and --force cannot be used together", err)


if __name__ == "__main__":
    unittest.main()
