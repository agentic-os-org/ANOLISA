# Copyright 2026 Alibaba Cloud
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Regression tests for blank/whitespace HOME and USERPROFILE handling in scripts."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

_ALL_SCRIPTS = (
    "configure_model",
    "configure_openclaw",
    "setup_env",
    "check_openclaw_env",
    "prompt_task",
)
_SAFE_HOME_SCRIPTS = (
    "configure_openclaw",
    "setup_env",
    "check_openclaw_env",
)


def _load_script(name: str):
    path = SCRIPTS_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"_test_blank_home_{name}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except ModuleNotFoundError as exc:
        if name != "prompt_task" or exc.name != "httpx":
            raise
        with mock.patch.dict(sys.modules, {"httpx": mock.MagicMock()}):
            spec.loader.exec_module(module)
    return module


class _FakeOS:
    def __init__(self, name: str) -> None:
        self.name = name
        self.environ = os.environ
        self.fspath = os.fspath


class TestBlankHomePathResolution(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.modules = {name: _load_script(name) for name in _ALL_SCRIPTS}

    def test_posix_blank_home_keeps_tilde_unexpanded(self) -> None:
        for blank in ("", "   ", "\t\n "):
            for name, mod in self.modules.items():
                with self.subTest(script=name, home=blank):
                    with mock.patch.dict(os.environ, {"HOME": blank}, clear=False):
                        with mock.patch.object(mod, "os", _FakeOS("posix")):
                            self.assertEqual(mod._expand_path("~/claw-eval"), Path("~/claw-eval"))
                            self.assertEqual(mod._expand_path("~"), Path("~"))
                            self.assertEqual(mod._expand_path("/tmp/demo"), Path("/tmp/demo"))

    def test_windows_blank_userprofile_or_homepath_keeps_tilde_unexpanded(self) -> None:
        for blank in ("", "   "):
            for name, mod in self.modules.items():
                with self.subTest(script=name, userprofile=blank):
                    with mock.patch.dict(os.environ, {"USERPROFILE": blank}, clear=False):
                        with mock.patch.object(mod, "os", _FakeOS("nt")):
                            self.assertEqual(mod._expand_path("~/claw-eval"), Path("~/claw-eval"))
                            self.assertEqual(mod._expand_path("~\\claw-eval"), Path("~\\claw-eval"))

                with self.subTest(script=name, homepath=blank):
                    env = dict(os.environ)
                    env.pop("USERPROFILE", None)
                    env["HOMEPATH"] = blank
                    with mock.patch.dict(os.environ, env, clear=True):
                        with mock.patch.object(mod, "os", _FakeOS("nt")):
                            self.assertEqual(mod._expand_path("~/claw-eval"), Path("~/claw-eval"))

    def test_normal_home_still_expands_tilde(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            expected_home = Path(tmp)
            for name, mod in self.modules.items():
                with self.subTest(script=name):
                    with mock.patch.dict(
                        os.environ,
                        {"HOME": tmp, "USERPROFILE": tmp},
                        clear=False,
                    ):
                        self.assertEqual(
                            mod._expand_path("~/claw-eval"),
                            expected_home / "claw-eval",
                        )

    def test_safe_home_falls_back_to_cwd_when_home_env_is_blank(self) -> None:
        cwd = Path.cwd()
        for name in _SAFE_HOME_SCRIPTS:
            mod = self.modules[name]
            for blank in ("", "   "):
                with self.subTest(script=name, posix_home=blank):
                    with mock.patch.dict(os.environ, {"HOME": blank}, clear=False):
                        with mock.patch.object(mod, "os", _FakeOS("posix")):
                            self.assertEqual(mod._safe_home(), cwd)
                with self.subTest(script=name, nt_userprofile=blank):
                    with mock.patch.dict(os.environ, {"USERPROFILE": blank}, clear=False):
                        with mock.patch.object(mod, "os", _FakeOS("nt")):
                            self.assertEqual(mod._safe_home(), cwd)

    def test_check_openclaw_env_resolve_config_with_blank_home(self) -> None:
        mod = self.modules["check_openclaw_env"]
        cwd = Path.cwd()
        env = dict(os.environ)
        env["HOME"] = ""
        env.pop("OPENCLAW_CONFIG", None)
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch.object(mod, "os", _FakeOS("posix")):
                self.assertEqual(
                    mod.resolve_openclaw_config_path(),
                    cwd / ".openclaw" / "openclaw.json",
                )
                self.assertEqual(
                    mod.resolve_openclaw_config_path("~/custom/openclaw.json"),
                    Path("~/custom/openclaw.json"),
                )

    def test_configure_model_cli_does_not_resolve_tilde_to_root_when_home_blank(self) -> None:
        script = SCRIPTS_DIR / "configure_model.py"
        for blank in ("", "   "):
            with self.subTest(home=blank):
                with tempfile.TemporaryDirectory() as tmp:
                    env = dict(os.environ)
                    env["HOME"] = blank
                    proc = subprocess.run(
                        [
                            sys.executable,
                            str(script),
                            "--config-dir",
                            "~/claw-eval",
                            "--api-key",
                            "sk-test-blank-home",
                        ],
                        cwd=tmp,
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                    expected = Path(tmp) / "~" / "claw-eval" / "config.yaml"
                    self.assertTrue(
                        expected.is_file(),
                        msg=f"Expected {expected} to exist; stdout={proc.stdout!r}",
                    )


if __name__ == "__main__":
    unittest.main()
