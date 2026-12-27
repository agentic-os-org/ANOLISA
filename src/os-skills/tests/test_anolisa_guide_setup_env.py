"""Regression test for ANOLISA guide's local dependency verification."""
import contextlib
import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "others/anolisa-guide/scripts/setup_env.py"


class SetupEnvironmentTests(unittest.TestCase):
    def run_setup(self, *, install_status=0, imports_after=False, existing=False, args=()):
        spec = importlib.util.spec_from_file_location("guide_setup", SCRIPT)
        guide = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(guide)
        with tempfile.TemporaryDirectory() as tmp:
            guide.VENV_DIR = Path(tmp) / "venv"
            guide.CACHE_DIR = Path(tmp) / "docs"
            venv_python = guide.get_venv_python()
            imports_work = existing
            calls = []

            def create():
                venv_python.parent.mkdir(parents=True, exist_ok=True)
                venv_python.touch()

            if existing:
                create()

            def run(command, **_):
                if command[:3] == [sys.executable, "-m", "venv"]:
                    calls.append("create")
                    create()
                    return subprocess.CompletedProcess(command, 0)
                if command[:4] == [str(venv_python), "-m", "pip", "install"]:
                    nonlocal imports_work
                    calls.append("install")
                    imports_work = imports_after
                    return subprocess.CompletedProcess(command, install_status)
                if command[:2] == [str(venv_python), "-c"]:
                    calls.append("check")
                    return subprocess.CompletedProcess(command, int(not imports_work))
                raise AssertionError(f"Unexpected command: {command[:3]}")

            out = io.StringIO()
            with (
                contextlib.redirect_stdout(out),
                patch.object(guide.sys, "argv", [str(SCRIPT), *args]),
                patch.object(guide.subprocess, "run", side_effect=run),
                self.assertRaises(SystemExit) as exit_call,
            ):
                guide.main()
            return exit_call.exception.code, out.getvalue(), calls

    def test_pip_success_does_not_imply_importable_dependencies(self):
        status, output, calls = self.run_setup()
        self.assertEqual(status, 1, output)
        self.assertNotIn("[完成]", output)
        self.assertEqual(calls, ["create", "install", "check"])

    def test_fresh_working_environment_reports_success(self):
        status, output, _ = self.run_setup(imports_after=True)
        self.assertEqual(status, 0, output)
        self.assertIn("[完成]", output)

    def test_existing_working_environment_is_reused(self):
        status, output, calls = self.run_setup(existing=True)
        self.assertEqual(status, 0, output)
        self.assertEqual(calls, ["check"])

    def test_failed_pip_never_reports_success(self):
        status, output, calls = self.run_setup(install_status=1)
        self.assertEqual(status, 1, output)
        self.assertEqual(calls, ["create", "install"])

    def test_check_only_has_no_install(self):
        status, output, calls = self.run_setup(args=("--check",))
        self.assertEqual(status, 1, output)
        self.assertIn("NOT_READY", output)
        self.assertEqual(calls, [])

    def test_check_and_force_are_mutually_exclusive(self):
        for flags in (("--check", "--force"), ("--force", "--check")):
            with self.subTest(flags=flags):
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    status, output, calls = self.run_setup(args=flags)
                self.assertEqual(status, 2, err.getvalue())
                self.assertEqual(output, "")
                self.assertEqual(calls, [])
                self.assertIn("not allowed with argument", err.getvalue())

    def test_existing_broken_venv_recreates_in_clean_directory_without_force(self):
        spec = importlib.util.spec_from_file_location("guide_setup_clear", SCRIPT)
        guide = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(guide)
        recorded, out = [], io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            guide.USER_CACHE_DIR, guide.VENV_DIR = root, root / ".venv"
            guide.CACHE_DIR = root / "skills" / "anolisa-guide" / "reference"
            venv_python = guide.get_venv_python()
            venv_python.parent.mkdir(parents=True)
            venv_python.symlink_to(root / "missing-python-binary")

            def fake_run(command, **_):
                recorded.append(list(command))
                if command[:3] == [sys.executable, "-m", "venv"]:
                    self.assertFalse(guide.VENV_DIR.exists())
                    venv_python.parent.mkdir(parents=True)
                    venv_python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                return subprocess.CompletedProcess(command, 0)

            with contextlib.redirect_stdout(out), patch.object(guide.sys, "argv", [str(SCRIPT)]), patch.object(guide.subprocess, "run", side_effect=fake_run), self.assertRaises(SystemExit) as exit_call:
                guide.main()
            self.assertEqual(exit_call.exception.code, 0, out.getvalue())
            self.assertEqual(recorded[0], [sys.executable, "-m", "venv", str(guide.VENV_DIR)])
            self.assertEqual(list(root.glob("*.backup.*")), [])
            self.assertTrue(venv_python.exists())
            self.assertIn("[完成]", out.getvalue())

    def test_main_isolates_check_and_install_subprocesses_from_caller_env(self):
        spec = importlib.util.spec_from_file_location("guide_setup_isolated", SCRIPT)
        guide = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(guide)
        recorded, out = [], io.StringIO()
        broad_pip_overrides = {
            "PIP_USER": "1", "PIP_TARGET": "/tmp/outside-target", "PIP_PREFIX": "/tmp/outside-prefix",
            "PIP_ROOT": "/tmp/outside-root", "PIP_DRY_RUN": "1", "PIP_NO_DEPS": "1",
            "PIP_NO_INDEX": "1", "PIP_CONFIG_FILE": "/tmp/pip.conf", "PIP_CONSTRAINT": "/tmp/constraints.txt",
            "PIP_FIND_LINKS": "/tmp/wheels", "PIP_EXTRA_INDEX_URL": "https://extra.example.invalid/simple",
            "PIP_TRUSTED_HOST": "extra.example.invalid", "PIP_REQUIRE_HASHES": "1",
            "PIP_REQUIRE_VIRTUALENV": "1", "PIP_NO_BUILD_ISOLATION": "1", "PIP_CACHE_DIR": "/tmp/pip-cache",
            "PIP_BREAK_SYSTEM_PACKAGES": "1", "PIP_DISABLE_PIP_VERSION_CHECK": "1", "PIP_NO_INPUT": "1",
            "PIP_INDEX_URL_EXTRA": "https://leak.example.invalid/simple",
        }
        polluted_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HTTPS_PROXY": "http://proxy.example.internal:3128",
            "HTTP_PROXY": "http://proxy.example.internal:3128", "NO_PROXY": "localhost,127.0.0.1",
            "PIP_INDEX_URL": "https://pypi.example.internal/simple", "PYTHONHOME": "/invalid/python-home",
            "PYTHONPATH": "/invalid/python-path", **broad_pip_overrides,
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            guide.USER_CACHE_DIR, guide.VENV_DIR = root, root / ".venv"
            guide.CACHE_DIR = root / "skills" / "anolisa-guide" / "reference"
            venv_python = guide.get_venv_python()

            def fake_run(command, **kwargs):
                recorded.append((list(command), kwargs.get("cwd"), kwargs.get("env")))
                if command[:3] == [sys.executable, "-m", "venv"]:
                    venv_python.parent.mkdir(parents=True, exist_ok=True)
                    venv_python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                return subprocess.CompletedProcess(command, 0)

            with patch.dict(os.environ, polluted_env, clear=True), contextlib.redirect_stdout(out), patch.object(guide.sys, "argv", [str(SCRIPT)]), patch.object(guide.subprocess, "run", side_effect=fake_run), self.assertRaises(SystemExit) as exit_call:
                guide.main()
            self.assertEqual(exit_call.exception.code, 0, out.getvalue())
            install_call = next(item for item in recorded if item[0][:4] == [str(venv_python), "-m", "pip", "install"])
            check_call = next(item for item in recorded if item[0][:2] == [str(venv_python), "-c"])
            self.assertEqual(install_call[1], str(guide.VENV_DIR))
            self.assertEqual(check_call[1], str(guide.VENV_DIR))
            for key in ("PYTHONHOME", "PYTHONPATH") + tuple(broad_pip_overrides):
                self.assertNotIn(key, install_call[2], f"{key} leaked into install subprocess")
            for key in ("PYTHONHOME", "PYTHONPATH"):
                self.assertNotIn(key, check_call[2])
            for key in broad_pip_overrides:
                self.assertEqual(check_call[2][key], polluted_env[key], f"{key} must stay for non-install probes")
            for key in ("PIP_INDEX_URL", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "PATH"):
                self.assertEqual(install_call[2][key], polluted_env[key])
                self.assertEqual(check_call[2][key], polluted_env[key])

    def test_stat_permission_error_degrades_check_and_setup_without_traceback(self):
        spec = importlib.util.spec_from_file_location("guide_setup_oserror", SCRIPT)
        guide = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(guide)
        real_symlink, out, err = Path.is_symlink, io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            guide.USER_CACHE_DIR, guide.VENV_DIR, guide.CACHE_DIR = Path(tmp) / "locked", Path(tmp) / "locked" / ".venv", Path(tmp) / "locked" / "skills" / "anolisa-guide" / "reference"
            deny = lambda p: (_ for _ in ()).throw(PermissionError(13, "Permission denied", str(p))) if str(p).startswith(str(guide.USER_CACHE_DIR)) else real_symlink(p)
            with patch.object(Path, "is_symlink", deny), patch.object(guide.subprocess, "run") as run_mock, contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                with self.assertRaises(SystemExit) as check_exit: guide.main(["--check"])
                with self.assertRaises(SystemExit) as setup_exit: guide.main([])
            self.assertEqual((check_exit.exception.code, out.getvalue().strip(), setup_exit.exception.code, "[失败]" in err.getvalue()), (1, "NOT_READY", 1, True))
            run_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
