#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Regression tests for isolating anolisa-guide venv checks and pip installs from caller cwd and env."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

# Must precede the local import so test discovery never creates __pycache__ in the tracked skill tree.
sys.dont_write_bytecode = True

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "others" / "anolisa-guide" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import check_docs
import setup_env

STRIPPED_PIP_OVERRIDE_VARS = (
    "PIP_USER", "PIP_TARGET", "PIP_PREFIX", "PIP_ROOT", "PIP_DRY_RUN", "PIP_NO_DEPS",
    "PIP_NO_INDEX", "PIP_CONFIG_FILE", "PIP_CONSTRAINT", "PIP_FIND_LINKS",
    "PIP_EXTRA_INDEX_URL", "PIP_TRUSTED_HOST", "PIP_REQUIRE_HASHES",
    "PIP_REQUIRE_VIRTUALENV", "PIP_NO_BUILD_ISOLATION", "PIP_CACHE_DIR",
    "PIP_BREAK_SYSTEM_PACKAGES", "PIP_DISABLE_PIP_VERSION_CHECK", "PIP_NO_INPUT",
    "PIP_PROXY", "PIP_INDEX_URL_EXTRA",
)


class TestAnolisaGuideVenvEnvIsolation(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name)
        self.venv_dir = self.root / "anolisa" / ".venv"
        self.caller_cwd = self.root / "caller_workdir"
        self.caller_cwd.mkdir(parents=True)
        self.external_pypath = self.root / "external_pypath"
        self.external_pypath.mkdir(parents=True)
        self.orig_cwd = os.getcwd()
        self.addCleanup(os.chdir, self.orig_cwd)

    def _create_isolated_venv_without_pip(self) -> Path:
        self.venv_dir.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(self.venv_dir)], check=True, capture_output=True, timeout=30)
        return next(self.venv_dir.glob("lib/python*/site-packages"))

    def _write_modules(self, directory: Path, modules: dict) -> None:
        for name, body in modules.items():
            (directory / f"{name}.py").write_text(body, encoding="utf-8")

    def _write_crawl_deps(self, site_packages: Path, preamble: str = "") -> None:
        self._write_modules(site_packages, {
            "requests": preamble + "get = HTTPError = object\n",
            "bs4": "BeautifulSoup = object\n",
            "markdownify": "markdownify = object\nclass MarkdownConverter:\n    convert_hN = object\n",
        })

    def test_isolated_venv_env_helper_strips_overrides_without_mutating_os_environ(self) -> None:
        baseline = {
            "PATH": "/usr/local/bin:/usr/bin:/bin", "HTTPS_PROXY": "http://proxy.corp.internal:8080",
            "HTTP_PROXY": "http://proxy.corp.internal:8080", "NO_PROXY": "localhost,127.0.0.1",
            "PIP_INDEX_URL": "https://mirror.corp.internal/pypi/simple",
            "PIP_INDEX_URL_EXTRA": "https://leak.example.invalid/simple",
            "PYTHONHOME": str(self.root / "broken_pythonhome"), "PYTHONPATH": str(self.external_pypath),
            "PIP_USER": "1", "PIP_TARGET": str(self.root / "pip_target"), "PIP_PREFIX": str(self.root / "pip_prefix"),
            "PIP_ROOT": str(self.root / "pip_root"), "PIP_DRY_RUN": "1", "PIP_NO_DEPS": "1",
            "PIP_NO_INDEX": "1", "PIP_CONFIG_FILE": str(self.root / "pip.conf"),
            "PIP_CONSTRAINT": str(self.root / "constraints.txt"), "PIP_FIND_LINKS": str(self.root / "wheels"),
            "PIP_EXTRA_INDEX_URL": "https://extra.example.invalid/simple",
            "PIP_TRUSTED_HOST": "extra.example.invalid", "PIP_REQUIRE_HASHES": "1",
            "PIP_REQUIRE_VIRTUALENV": "1", "PIP_NO_BUILD_ISOLATION": "1",
            "PIP_CACHE_DIR": str(self.root / "pip_cache"), "PIP_BREAK_SYSTEM_PACKAGES": "1",
            "PIP_DISABLE_PIP_VERSION_CHECK": "1", "PIP_NO_INPUT": "1",
            "PIP_PROXY": "http://proxy.invalid:3128",
            "PYTHONWARNINGS": "error", "PYTHONINSPECT": "1",
        }
        with mock.patch.dict(os.environ, baseline, clear=True):
            check_env = setup_env._isolated_venv_env()
            install_env = setup_env._isolated_venv_env(strip_pip_overrides=True)
            self.assertEqual(os.environ["PYTHONHOME"], baseline["PYTHONHOME"])
            self.assertEqual(os.environ["PYTHONPATH"], baseline["PYTHONPATH"])
            self.assertEqual(os.environ["PYTHONWARNINGS"], "error")
            self.assertEqual(os.environ["PIP_USER"], "1")

        self.assertNotIn("PYTHONHOME", check_env)
        self.assertNotIn("PYTHONPATH", check_env)
        self.assertNotIn("PYTHONWARNINGS", check_env)
        self.assertNotIn("PYTHONINSPECT", check_env)
        self.assertEqual(check_env["HTTPS_PROXY"], baseline["HTTPS_PROXY"])
        self.assertEqual(check_env["PATH"], baseline["PATH"])
        self.assertEqual(check_env["PIP_USER"], "1")
        self.assertEqual(check_env["PIP_NO_INDEX"], "1")
        self.assertEqual(check_env["PIP_INDEX_URL_EXTRA"], baseline["PIP_INDEX_URL_EXTRA"])

        for key in ("PYTHONHOME", "PYTHONPATH", "PYTHONWARNINGS", "PYTHONINSPECT") + STRIPPED_PIP_OVERRIDE_VARS:
            self.assertNotIn(key, install_env, f"{key} must be stripped for pip install inside venv")
        self.assertEqual(install_env["HTTPS_PROXY"], baseline["HTTPS_PROXY"])
        self.assertEqual(install_env["HTTP_PROXY"], baseline["HTTP_PROXY"])
        self.assertEqual(install_env["NO_PROXY"], baseline["NO_PROXY"])
        self.assertEqual(install_env["PIP_INDEX_URL"], baseline["PIP_INDEX_URL"])
        self.assertEqual(install_env["PATH"], baseline["PATH"])

    def test_check_venv_ignores_stray_modules_in_caller_cwd_and_pythonpath(self) -> None:
        self._create_isolated_venv_without_pip()
        stray = {"requests": "SOURCE = 'stray'\n", "bs4": "SOURCE = 'stray'\n", "markdownify": "SOURCE = 'stray'\n"}
        self._write_modules(self.caller_cwd, stray)
        self._write_modules(self.external_pypath, stray)
        os.chdir(self.caller_cwd)

        for label, extra_env in (("cwd_only", {}), ("pythonpath_and_cwd", {"PYTHONPATH": str(self.external_pypath)})):
            with self.subTest(case=label), mock.patch.dict(os.environ, extra_env), mock.patch.object(setup_env, "VENV_DIR", self.venv_dir):
                self.assertFalse(setup_env.check_venv(), f"{label}: stray requests/bs4/markdownify must not satisfy check_venv()")

    def test_check_venv_ignores_poisoned_cwd_pythonpath_and_pythonhome_for_healthy_venv(self) -> None:
        site_packages = self._create_isolated_venv_without_pip()
        self._write_crawl_deps(site_packages)
        self._write_modules(self.caller_cwd, {"requests": "raise RuntimeError('cwd shadowed requests')\n"})
        self._write_modules(self.external_pypath, {"bs4": "raise RuntimeError('PYTHONPATH shadowed bs4')\n"})
        broken_home = self.root / "broken_pythonhome"
        broken_home.mkdir()
        os.chdir(self.caller_cwd)

        poison_env = {"PYTHONPATH": str(self.external_pypath), "PYTHONHOME": str(broken_home)}
        with mock.patch.dict(os.environ, poison_env), mock.patch.object(setup_env, "VENV_DIR", self.venv_dir):
            self.assertTrue(setup_env.check_venv(), "healthy venv must pass check_venv() despite poisoned cwd, PYTHONPATH, and PYTHONHOME")

    def test_install_dependencies_runs_in_venv_dir_and_strips_pip_and_python_overrides(self) -> None:
        site_packages = self._create_isolated_venv_without_pip()
        report_file = self.root / "pip_probe_report.json"
        probe_pip_code = (
            "import json, os, sys\n"
            "with open(os.environ['ANOLISA_PROBE_REPORT'], 'w', encoding='utf-8') as fh:\n"
            "    json.dump({'cwd': os.getcwd(), 'argv': sys.argv[1:], 'env': dict(os.environ)}, fh)\n"
        )
        self._write_modules(site_packages, {"pip": probe_pip_code})
        self._write_modules(self.caller_cwd, {"pip": "raise SystemExit('cwd pip.py should never execute')\n"})
        self._write_modules(self.external_pypath, {"pip": "raise SystemExit('PYTHONPATH pip.py should never execute')\n"})
        broken_home = self.root / "broken_pythonhome"
        broken_home.mkdir()
        os.chdir(self.caller_cwd)

        injected_env = {
            "ANOLISA_PROBE_REPORT": str(report_file), "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HTTPS_PROXY": "http://proxy.example.internal:8443", "HTTP_PROXY": "http://proxy.example.internal:8443",
            "NO_PROXY": "localhost,127.0.0.1",
            "PIP_INDEX_URL": "https://mirror.example.internal/simple",
            "PIP_INDEX_URL_EXTRA": "https://leak.example.invalid/simple",
            "PYTHONHOME": str(broken_home), "PYTHONPATH": str(self.external_pypath),
            "PIP_USER": "1", "PIP_TARGET": str(self.root / "outside_target"),
            "PIP_PREFIX": str(self.root / "outside_prefix"), "PIP_ROOT": str(self.root / "outside_root"),
            "PIP_DRY_RUN": "1", "PIP_NO_DEPS": "1",
            "PIP_NO_INDEX": "1", "PIP_CONFIG_FILE": str(self.root / "pip.conf"),
            "PIP_CONSTRAINT": str(self.root / "constraints.txt"), "PIP_FIND_LINKS": str(self.root / "wheels"),
            "PIP_EXTRA_INDEX_URL": "https://extra.example.invalid/simple",
            "PIP_TRUSTED_HOST": "extra.example.invalid", "PIP_REQUIRE_HASHES": "1",
            "PIP_REQUIRE_VIRTUALENV": "1", "PIP_NO_BUILD_ISOLATION": "1",
            "PIP_CACHE_DIR": str(self.root / "pip_cache"), "PIP_BREAK_SYSTEM_PACKAGES": "1",
            "PIP_DISABLE_PIP_VERSION_CHECK": "1", "PIP_NO_INPUT": "1",
            "PIP_PROXY": "http://proxy.invalid:3128",
        }
        with mock.patch.dict(os.environ, injected_env), mock.patch.object(setup_env, "VENV_DIR", self.venv_dir):
            self.assertTrue(setup_env.install_dependencies(), "install_dependencies() must succeed using venv pip despite caller overrides")

        report = json.loads(report_file.read_text(encoding="utf-8"))
        self.assertEqual(Path(report["cwd"]).resolve(), self.venv_dir.resolve())
        self.assertEqual(report["argv"][:3], ["install", "--quiet", "--disable-pip-version-check"])
        self.assertEqual(report["argv"][3:], setup_env.DEPENDENCIES)
        for forbidden in ("PYTHONHOME", "PYTHONPATH") + STRIPPED_PIP_OVERRIDE_VARS:
            self.assertNotIn(forbidden, report["env"], f"leaked {forbidden} into pip subprocess environment")
        self.assertEqual(report["env"]["HTTPS_PROXY"], injected_env["HTTPS_PROXY"])
        self.assertEqual(report["env"]["HTTP_PROXY"], injected_env["HTTP_PROXY"])
        self.assertEqual(report["env"]["NO_PROXY"], injected_env["NO_PROXY"])
        self.assertEqual(report["env"]["PIP_INDEX_URL"], injected_env["PIP_INDEX_URL"])
        self.assertEqual(report["env"]["PATH"], injected_env["PATH"])

    def test_create_venv_ignores_stray_venv_py_in_caller_cwd_pythonpath_and_pythonhome(self) -> None:
        self._write_modules(self.caller_cwd, {"venv": "raise SystemExit('stray cwd venv.py must not run')\n"})
        self._write_modules(self.external_pypath, {"venv": "raise SystemExit('stray PYTHONPATH venv.py must not run')\n"})
        broken_home = self.root / "broken_pythonhome"
        broken_home.mkdir()
        os.chdir(self.caller_cwd)
        cache_dir = self.root / "anolisa" / "skills" / "anolisa-guide" / "reference"
        poison_env = {"PYTHONPATH": str(self.external_pypath), "PYTHONHOME": str(broken_home)}
        with mock.patch.dict(os.environ, poison_env), \
             mock.patch.object(setup_env, "USER_CACHE_DIR", self.root / "anolisa"), \
             mock.patch.object(setup_env, "VENV_DIR", self.venv_dir), \
             mock.patch.object(setup_env, "CACHE_DIR", cache_dir):
            self.assertTrue(setup_env.create_venv(), "create_venv() must ignore stray venv.py and invalid PYTHONHOME")
        self.assertTrue((self.venv_dir / "bin" / "python").exists())

    def test_check_docs_entry_point_isolates_check_venv_ensure_venv_and_subprocess_env(self) -> None:
        site_packages = self._create_isolated_venv_without_pip()
        stray = {"requests": "SOURCE = 'stray'\n", "bs4": "SOURCE = 'stray'\n", "markdownify": "SOURCE = 'stray'\n"}
        self._write_modules(self.caller_cwd, stray)
        self._write_modules(self.external_pypath, stray)
        broken_home = self.root / "broken_pythonhome"
        broken_home.mkdir()
        os.chdir(self.caller_cwd)
        poison_env = {
            "PYTHONPATH": str(self.external_pypath),
            "PYTHONHOME": str(broken_home),
            "PYTHONWARNINGS": "error",
            "PYTHONINSPECT": "1",
            "HTTPS_PROXY": "http://proxy.test:8080",
        }

        def assert_isolated(env):
            for key in ("PYTHONHOME", "PYTHONPATH", "PYTHONWARNINGS", "PYTHONINSPECT"):
                self.assertNotIn(key, env)
            self.assertEqual(env["HTTPS_PROXY"], poison_env["HTTPS_PROXY"])

        with mock.patch.dict(os.environ, poison_env, clear=True), mock.patch.object(check_docs, "VENV_DIR", self.venv_dir):
            assert_isolated(check_docs._build_subprocess_env())
            self.assertFalse(check_docs.check_venv(), "stray modules must not satisfy a missing dependency")

            failed = subprocess.CompletedProcess([], 1, stdout="", stderr="[失败] simulated")
            with mock.patch.object(check_docs.subprocess, "run", return_value=failed) as run:
                self.assertIsNone(check_docs.ensure_venv())
            probe, setup = run.call_args_list
            self.assertEqual(probe[0][0][1], "-c")
            self.assertEqual(Path(setup[0][0][1]), SCRIPTS_DIR / "setup_env.py")
            assert_isolated(probe[1]["env"])
            assert_isolated(setup[1]["env"])

            # The real import probe must tolerate a warning without triggering a rebuild.
            self._write_crawl_deps(site_packages, "import warnings\nwarnings.warn('probe')\n")
            self._write_modules(self.caller_cwd, {"requests": "raise RuntimeError('cwd poisoned requests')\n"})
            marker = site_packages / "marker.txt"
            marker.write_text("keep", encoding="utf-8")
            self.assertTrue(check_docs.check_venv())
            with mock.patch.object(check_docs.subprocess, "run", wraps=subprocess.run) as reuse:
                self.assertEqual(check_docs.ensure_venv(), check_docs.get_venv_python())
            reuse.assert_called_once()
            self.assertEqual(reuse.call_args[0][0][1], "-c")
            assert_isolated(reuse.call_args[1]["env"])
            self.assertEqual(marker.read_text(encoding="utf-8"), "keep")

            with mock.patch.object(check_docs, "USER_CACHE_DIR", self.venv_dir.parent), \
                 mock.patch.object(check_docs, "ensure_venv", return_value=check_docs.get_venv_python()), \
                 mock.patch.object(check_docs, "check_freshness", return_value=(True, "fixture")), \
                 mock.patch.object(check_docs.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as crawl:
                self.assertTrue(check_docs.run_crawl(self.venv_dir.parent / "out"))
            crawl.assert_called_once()
            self.assertEqual(Path(crawl.call_args[0][0][1]), SCRIPTS_DIR / "crawl_docs.py")
            assert_isolated(crawl.call_args[1]["env"])
            self.assertEqual(os.environ["PYTHONWARNINGS"], "error")
            self.assertEqual(os.environ["PYTHONINSPECT"], "1")


if __name__ == "__main__":
    unittest.main()
