# SPDX-License-Identifier: Apache-2.0
"""Verify install_tokenless_plugin degrades cleanly when bash cannot be launched."""

from __future__ import annotations

import argparse
import contextlib
import errno
import importlib.util
import io
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "install-openclaw"
    / "scripts"
    / "install_openclaw.py"
)


def _load_installer():
    spec = importlib.util.spec_from_file_location("install_openclaw_tokenless_oserror", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class OpenClawTokenlessPluginOSErrorTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load_installer()

    def test_oserror_launching_bash_warns_instead_of_crashing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            adapter_dir = Path(tmp)
            (adapter_dir / "manifest.json").write_text("{}", encoding="utf-8")
            script = adapter_dir / "openclaw" / "scripts" / "install.sh"
            script.parent.mkdir(parents=True)
            script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

            args = argparse.Namespace(
                config="",
                dry_run=False,
                skip_tokenless=False,
            )
            buf = io.StringIO()
            with (
                mock.patch.object(self.mod, "find_tokenless_adapter_dir", return_value=adapter_dir),
                mock.patch.object(self.mod, "openclaw_env", return_value={}),
                mock.patch.object(
                    self.mod,
                    "run_command",
                    side_effect=FileNotFoundError("bash not found"),
                ),
                contextlib.redirect_stdout(buf),
            ):
                self.mod.install_tokenless_plugin(args)

        output = buf.getvalue()
        self.assertIn("tokenless plugin installation failed: bash not found", output)
        self.assertIn("You can install it later with:", output)
        self.assertIn(str(script), output)

    def test_install_script_probe_oserror_degrades_without_launching_bash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            adapter_dir = Path(tmp) / "adapter"
            adapter_dir.mkdir()
            (adapter_dir / "manifest.json").write_text("{}", encoding="utf-8")
            script = adapter_dir / "openclaw" / "scripts" / "install.sh"
            args = argparse.Namespace(config="", dry_run=False, skip_tokenless=False)
            buf = io.StringIO()
            with mock.patch.object(self.mod, "find_tokenless_adapter_dir", return_value=adapter_dir), mock.patch.object(Path, "is_file", side_effect=PermissionError(errno.EACCES, "Permission denied")), mock.patch.object(self.mod, "run_command") as run_mock, contextlib.redirect_stdout(buf):
                self.mod.install_tokenless_plugin(args)
        run_mock.assert_not_called()
        self.assertIn(f"cannot inspect tokenless install script {script}: [Errno {errno.EACCES}] Permission denied", buf.getvalue())

    def test_fallback_hint_shell_quotes_paths_containing_spaces(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            adapter_dir = Path(tmp) / "tokenless adapter dir"
            script = adapter_dir / "openclaw" / "scripts" / "install.sh"
            script.parent.mkdir(parents=True)
            (adapter_dir / "manifest.json").write_text("{}", encoding="utf-8")
            script.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            args = argparse.Namespace(config="", dry_run=False, skip_tokenless=False)
            buf = io.StringIO()
            err = subprocess.CalledProcessError(1, ["bash", str(script)])
            with mock.patch.object(self.mod, "find_tokenless_adapter_dir", return_value=adapter_dir), mock.patch.object(self.mod, "openclaw_env", return_value={}), mock.patch.object(self.mod, "run_command", side_effect=err), contextlib.redirect_stdout(buf):
                self.mod.install_tokenless_plugin(args)
        self.assertIn(f"ANOLISA_ADAPTER_DIR={shlex.quote(str(adapter_dir))} bash {shlex.quote(str(script))}", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
