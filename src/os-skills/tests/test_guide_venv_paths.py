#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Both guide utilities must use the interpreter created by the host venv layout."""

import importlib.util
import subprocess
import sys
import tempfile
import unittest
import venv
from pathlib import Path
from types import ModuleType
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / "others/anolisa-guide/scripts"


def load_script(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    with mock.patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
        spec.loader.exec_module(module)
    return module


setup_env = load_script("setup_env")
check_docs = load_script("check_docs")


class GuideVenvTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.venv_dir = Path(self.temp_dir.name) / ".venv"
        self.interpreters = {
            "win32": self.venv_dir / "Scripts/python.exe",
            "linux": self.venv_dir / "bin/python",
        }
        for interpreter in self.interpreters.values():
            interpreter.parent.mkdir(parents=True)
            interpreter.touch()
        for module in (setup_env, check_docs):
            patcher = mock.patch.object(module, "VENV_DIR", self.venv_dir)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_both_utilities_select_the_host_layout(self) -> None:
        for platform, interpreter in self.interpreters.items():
            for module in (setup_env, check_docs):
                with self.subTest(platform=platform, script=module.__name__):
                    with mock.patch.object(sys, "platform", platform):
                        self.assertEqual(module.get_venv_python(), interpreter)

    def test_readiness_checks_use_the_selected_interpreter(self) -> None:
        for platform, interpreter in self.interpreters.items():
            for module in (setup_env, check_docs):
                with self.subTest(platform=platform, script=module.__name__):
                    with mock.patch.object(sys, "platform", platform), mock.patch.object(
                        subprocess, "run", return_value=subprocess.CompletedProcess([], 0)
                    ) as run:
                        self.assertTrue(module.check_venv())
                    run.assert_called_once()
                    self.assertEqual(run.call_args.args[0][0], str(interpreter))

    def test_dependencies_installed_using_the_selected_python_module(self) -> None:
        for platform, interpreter in self.interpreters.items():
            with self.subTest(platform=platform):
                with mock.patch.object(sys, "platform", platform), mock.patch.object(
                    subprocess, "run", return_value=subprocess.CompletedProcess([], 0)
                ) as run:
                    self.assertTrue(setup_env.install_dependencies())
                run.assert_called_once()
                command = run.call_args.args[0]
                self.assertEqual(command[:4], [str(interpreter), "-m", "pip", "install"])
                dependencies = setup_env.DEPENDENCIES
                self.assertEqual(command[-len(dependencies) :], dependencies)

    def test_scripts_resolve_the_helper_in_isolated_mode(self) -> None:
        for name in ("check_docs", "setup_env"):
            with self.subTest(name=name):
                script = SCRIPTS / (name + ".py")
                result = subprocess.run(
                    [sys.executable, "-I", "-c",
                     "import runpy, sys; print(runpy.run_path(sys.argv[1])['get_venv_python']())",
                     str(script)],
                    cwd=self.temp_dir.name, capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("python", result.stdout)

    def test_real_temporary_venv_interpreter_is_found(self) -> None:
        actual_dir = Path(self.temp_dir.name) / "actual-venv"
        venv.EnvBuilder(with_pip=False).create(actual_dir)
        for module in (setup_env, check_docs):
            with mock.patch.object(module, "VENV_DIR", actual_dir):
                self.assertTrue(module.get_venv_python().is_file())


if __name__ == "__main__":
    unittest.main()
