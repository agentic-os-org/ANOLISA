#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""PYTHONWARNINGS must not turn a healthy anolisa-guide venv into a broken one.

PYTHONWARNINGS=error makes the import probe fail on any warning (for example
urllib3's NotOpenSSLWarning), so check_venv() returned False and setup_env
rebuilt the venv with --clear, wiping the healthy environment.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "others" / "anolisa-guide" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import setup_env

SCRIPT = SCRIPTS_DIR / "setup_env.py"


class WarningFixture(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.home = Path(self.tmpdir.name)
        self.root = self.home / ".cache"
        self.venv_dir = self.root / "anolisa" / ".venv"
        self.venv_dir.parent.mkdir(parents=True)
        subprocess.run(
            [sys.executable, "-m", "venv", "--without-pip", str(self.venv_dir)],
            check=True,
            capture_output=True,
            timeout=30,
        )
        site_packages = next(self.venv_dir.glob("lib/python*/site-packages"))
        (site_packages / "requests.py").write_text(
            "import warnings\nwarnings.warn('probe')\nget = HTTPError = object\n", encoding="utf-8"
        )
        (site_packages / "bs4.py").write_text("BeautifulSoup = object\n", encoding="utf-8")
        (site_packages / "markdownify.py").write_text(
            "markdownify = object\nclass MarkdownConverter:\n    convert_hN = object\n", encoding="utf-8"
        )
        (site_packages / "marker.txt").write_text("keep\n", encoding="utf-8")
        self.site_packages = site_packages


class WarningIsolationTests(WarningFixture):
    def setUp(self):
        super().setUp()
        locations = mock.patch.multiple(
            setup_env,
            VENV_DIR=self.venv_dir,
            USER_CACHE_DIR=self.root / "anolisa",
            CACHE_DIR=self.root / "anolisa" / "skills" / "anolisa-guide" / "reference",
        )
        locations.start()
        self.addCleanup(locations.stop)

    def test_check_venv_succeeds_under_pythonwarnings_error(self):
        with mock.patch.dict(os.environ, {"PYTHONWARNINGS": "error"}):
            self.assertTrue(setup_env.check_venv())

    def test_check_venv_probe_env_drops_pythonwarnings_and_pythoninspect(self):
        settings = {
            "PYTHONWARNINGS": "error",
            "PYTHONINSPECT": "1",
            "HTTPS_PROXY": "http://proxy.test:8080",
        }
        with mock.patch.dict(os.environ, settings):
            with mock.patch.object(setup_env.subprocess, "run") as run:
                run.return_value.returncode = 0
                self.assertTrue(setup_env.check_venv())
        captured = run.call_args[1]["env"]
        self.assertNotIn("PYTHONWARNINGS", captured)
        self.assertNotIn("PYTHONINSPECT", captured)
        self.assertEqual(captured["HTTPS_PROXY"], settings["HTTPS_PROXY"])

    def test_isolated_venv_env_helper_keeps_unrelated_variables(self):
        with mock.patch.dict(
            os.environ,
            {"PYTHONWARNINGS": "error", "PYTHONINSPECT": "1", "HTTPS_PROXY": "http://proxy.test:8080"},
            clear=True,
        ):
            env = setup_env._isolated_venv_env()
            self.assertNotIn("PYTHONWARNINGS", env)
            self.assertNotIn("PYTHONINSPECT", env)
            self.assertEqual(env["HTTPS_PROXY"], "http://proxy.test:8080")
            self.assertEqual(os.environ["PYTHONWARNINGS"], "error")

    def test_check_venv_still_fails_when_a_dependency_raises(self):
        (self.site_packages / "markdownify.py").write_text(
            "raise ImportError('missing dependency')\n", encoding="utf-8"
        )
        with mock.patch.dict(os.environ, {"PYTHONWARNINGS": "error"}):
            self.assertFalse(setup_env.check_venv())

    def test_main_skips_healthy_venv_under_pythonwarnings_error(self):
        with mock.patch.dict(os.environ, {"PYTHONWARNINGS": "error"}):
            with mock.patch.object(setup_env, "create_venv") as create_mock:
                with self.assertRaises(SystemExit) as raised:
                    setup_env.main([])
        self.assertEqual(raised.exception.code, 0)
        create_mock.assert_not_called()
        self.assertTrue((self.site_packages / "marker.txt").exists())

    def test_main_check_flag_reports_ready_under_pythonwarnings_error(self):
        with mock.patch.dict(os.environ, {"PYTHONWARNINGS": "error"}):
            with self.assertRaises(SystemExit) as raised:
                setup_env.main(["--check"])
        self.assertEqual(raised.exception.code, 0)


class WarningIsolationCliTests(WarningFixture):
    def _run_check(self, extra_env=None):
        env = {"PATH": os.defpath, "HOME": str(self.home)}
        env.update(extra_env or {})
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "--check"],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_check_reports_ready_under_pythonwarnings_error(self):
        result = self._run_check({"PYTHONWARNINGS": "error"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.strip(), str(self.venv_dir / "bin" / "python"))

    def test_check_still_reports_not_ready_for_missing_dependencies(self):
        self.site_packages.joinpath("requests.py").unlink()
        result = self._run_check({"PYTHONWARNINGS": "error"})
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(result.stdout.strip(), "NOT_READY")

    def test_setup_and_crawl_check_the_same_converter_api(self):
        env = {"PATH": os.defpath, "HOME": str(self.home)}
        check = (
            "import sys; sys.path.insert(0, sys.argv[1]); import check_docs; "
            "print(check_docs.check_venv())"
        )
        # Older releases import successfully but have no convert_hN hook.
        for module, content in (
            (None, ""),
            ("markdownify", "markdownify = object\nclass MarkdownConverter: pass\n"),
            ("bs4", ""),
            ("requests", "get = object\n"),
        ):
            with self.subTest(module=module):
                ready = module is None
                if module:
                    path = self.site_packages / (module + ".py")
                    original = path.read_text(encoding="utf-8")
                    path.write_text(content, encoding="utf-8")
                result = self._run_check()
                crawl = subprocess.run(
                    [sys.executable, "-I", "-B", "-c", check, str(SCRIPTS_DIR)],
                    env=env, capture_output=True, text=True, timeout=30, check=True,
                )
                if module:
                    path.write_text(original, encoding="utf-8")
                self.assertEqual(result.returncode, 0 if ready else 1, result.stderr)
                self.assertEqual(crawl.stdout.strip(), str(ready))
                self.assertTrue((self.site_packages / "marker.txt").is_file())

    def test_check_reports_ready_with_warning_filter_list(self):
        result = self._run_check({"PYTHONWARNINGS": "error::DeprecationWarning"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.strip(), str(self.venv_dir / "bin" / "python"))

    def test_check_ignores_poisoned_pythonpath_and_pythonwarnings(self):
        stray = self.home / "stray"
        stray.mkdir()
        (stray / "requests.py").write_text("raise RuntimeError('stray requests')\n", encoding="utf-8")
        result = self._run_check({"PYTHONWARNINGS": "error", "PYTHONPATH": str(stray)})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.strip(), str(self.venv_dir / "bin" / "python"))


if __name__ == "__main__":
    unittest.main()
