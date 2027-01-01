#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for OSError-safe tokenless adapter probing and shlex-quoted retry hints."""

from __future__ import annotations

import argparse
import contextlib
import errno
import importlib.util
import io
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
SCRIPT = Path(__file__).resolve().parents[1] / "ai" / "install-openclaw" / "scripts" / "install_openclaw.py"
SYSTEM_ADAPTER = Path("/usr/share/anolisa/adapters/tokenless")


def _load_installer():
    spec = importlib.util.spec_from_file_location("install_openclaw_tokenless_probe_oserror", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class TestOpenClawTokenlessProbeOSError(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load_installer()

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="openclaw-tokprobe-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.args = argparse.Namespace(config=str(self.root / "openclaw.json"), dry_run=False, skip_tokenless=False)

    def _create_adapter(self, adapter_dir: Path, exit_code: int = 0) -> Path:
        (adapter_dir / "openclaw" / "scripts").mkdir(parents=True)
        (adapter_dir / "manifest.json").write_text('{"name": "tokenless"}\n', encoding="utf-8")
        install_script = adapter_dir / "openclaw" / "scripts" / "install.sh"
        install_script.write_text(f"#!/bin/sh\nexit {exit_code}\n", encoding="utf-8")
        return install_script

    def _create_home_adapter(self, home_dir: Path) -> Path:
        adapter_dir = home_dir / ".local" / "share" / "anolisa" / "adapters" / "tokenless"
        self._create_adapter(adapter_dir)
        return adapter_dir

    def test_incomplete_adapter_does_not_hide_an_installed_plugin(self) -> None:
        home = self.root / "home"
        user_adapter = self._create_home_adapter(home)
        real_is_dir = Path.is_dir

        def without_system(path: Path) -> bool:
            return path != SYSTEM_ADAPTER and real_is_dir(path)

        for layout in ("complete", "missing", "directory"):
            with self.subTest(layout=layout):
                override = self.root / layout
                script = self._create_adapter(override)
                if layout != "complete":
                    script.unlink()
                if layout == "directory":
                    script.mkdir()
                env = {
                    "HOME": str(home),
                    "ANOLISA_TOKENLESS_ADAPTER_DIR": str(override),
                }
                with (
                    mock.patch.dict(os.environ, env),
                    mock.patch.object(Path, "is_dir", without_system),
                    mock.patch.object(self.mod, "run_command") as run,
                    contextlib.redirect_stdout(io.StringIO()),
                ):
                    self.mod.install_tokenless_plugin(self.args)
                selected = override if layout == "complete" else user_adapter
                run.assert_called_once()
                expected = selected / "openclaw/scripts/install.sh"
                self.assertEqual(run.call_args.args[0], ["bash", str(expected)])
                self.assertEqual(
                    run.call_args.kwargs["env"]["ANOLISA_ADAPTER_DIR"], str(selected)
                )

    def test_first_missing_script_is_reported_without_a_fallback(self) -> None:
        home = self.root / "home"
        user_adapter = self._create_home_adapter(home)
        (user_adapter / "openclaw/scripts/install.sh").unlink()
        override = self.root / "override"
        script = self._create_adapter(override)
        script.unlink()
        env = {"HOME": str(home), "ANOLISA_TOKENLESS_ADAPTER_DIR": str(override)}
        is_dir = Path.is_dir

        def visible(path: Path) -> bool:
            return path in (override, user_adapter) and is_dir(path)

        output = io.StringIO()
        with (
            mock.patch.dict(os.environ, env),
            mock.patch.object(Path, "is_dir", visible),
            mock.patch.object(self.mod, "run_command") as run,
            contextlib.redirect_stdout(output),
        ):
            self.mod.install_tokenless_plugin(self.args)
        run.assert_not_called()
        message = f"tokenless install script not found: {script}"
        self.assertIn(message, output.getvalue())

    def test_find_adapter_dir_skips_oserror_on_is_dir_and_falls_through(self) -> None:
        home_dir = self.root / "home-isdir"
        home_adapter = self._create_home_adapter(home_dir)
        blocked_env, orig_is_dir = self.root / "blocked-env-adapter", Path.is_dir
        errors = (
            PermissionError(errno.EACCES, "Permission denied", str(blocked_env)),
            OSError(errno.EIO, "Input/output error", str(blocked_env)),
            OSError(errno.ENAMETOOLONG, "File name too long", str(blocked_env)),
        )
        for exc in errors:
            with self.subTest(errno=exc.errno):
                def guarded_is_dir(path_obj: Path, current_exc: OSError = exc) -> bool:
                    if path_obj in (blocked_env, SYSTEM_ADAPTER):
                        raise current_exc
                    return orig_is_dir(path_obj)
                env_patch = {"HOME": str(home_dir), "ANOLISA_TOKENLESS_ADAPTER_DIR": str(blocked_env)}
                with mock.patch.dict(os.environ, env_patch, clear=False), mock.patch.object(Path, "is_dir", autospec=True, side_effect=guarded_is_dir):
                    self.assertEqual(self.mod.find_tokenless_adapter_dir(), home_adapter)

    def test_find_adapter_dir_skips_oserror_on_manifest_is_file_and_falls_through(self) -> None:
        home_dir = self.root / "home-manifest"
        home_adapter = self._create_home_adapter(home_dir)
        unreadable_adapter = self.root / "unreadable-manifest-adapter"
        unreadable_adapter.mkdir()
        blocked_manifest = unreadable_adapter / "manifest.json"
        orig_is_dir, orig_is_file = Path.is_dir, Path.is_file

        def guarded_is_dir(path_obj: Path) -> bool:
            return False if path_obj == SYSTEM_ADAPTER else orig_is_dir(path_obj)

        def guarded_is_file(path_obj: Path) -> bool:
            if path_obj == blocked_manifest:
                raise PermissionError(errno.EACCES, "Permission denied", str(path_obj))
            return orig_is_file(path_obj)

        env_patch = {"HOME": str(home_dir), "ANOLISA_TOKENLESS_ADAPTER_DIR": str(unreadable_adapter)}
        with mock.patch.dict(os.environ, env_patch, clear=False), mock.patch.object(Path, "is_dir", autospec=True, side_effect=guarded_is_dir), mock.patch.object(Path, "is_file", autospec=True, side_effect=guarded_is_file):
            self.assertEqual(self.mod.find_tokenless_adapter_dir(), home_adapter)

    def test_all_candidates_raising_oserror_returns_none_and_skips_plugin_cleanly(self) -> None:
        buf = io.StringIO()
        err = PermissionError(errno.EACCES, "Permission denied")
        with mock.patch.object(Path, "is_dir", side_effect=err), mock.patch.object(self.mod, "run_command") as run_mock, contextlib.redirect_stdout(buf):
            self.assertIsNone(self.mod.find_tokenless_adapter_dir())
            self.mod.install_tokenless_plugin(self.args)
        run_mock.assert_not_called()
        self.assertIn("tokenless adapter not found", buf.getvalue())

    def test_install_script_is_file_oserror_prints_diagnostic_and_returns(self) -> None:
        adapter_dir = self.root / "adapter-script-err"
        install_script = self._create_adapter(adapter_dir)
        for exc in (PermissionError(errno.EACCES, "Permission denied", str(install_script)), OSError(errno.EIO, "Input/output error", str(install_script))):
            with self.subTest(errno=exc.errno):
                buf = io.StringIO()
                with mock.patch.object(self.mod, "find_tokenless_adapter_dir", return_value=adapter_dir), mock.patch.object(Path, "is_file", side_effect=exc), mock.patch.object(self.mod, "run_command") as run_mock, contextlib.redirect_stdout(buf):
                    self.mod.install_tokenless_plugin(self.args)
                run_mock.assert_not_called()
                output = buf.getvalue()
                self.assertIn(f"cannot inspect tokenless install script {install_script}", output)
                self.assertIn(exc.strerror, output)

    def test_fallback_hint_shell_quotes_spaces_and_metacharacters(self) -> None:
        adapter_dir = self.root / "my adapter's $HOME dir"
        install_script = self._create_adapter(adapter_dir, exit_code=1)
        for exc in (subprocess.CalledProcessError(1, ["bash", str(install_script)]), FileNotFoundError(errno.ENOENT, "bash not found")):
            with self.subTest(error_type=type(exc).__name__):
                buf = io.StringIO()
                with mock.patch.object(self.mod, "find_tokenless_adapter_dir", return_value=adapter_dir), mock.patch.object(self.mod, "openclaw_env", return_value={}), mock.patch.object(self.mod, "run_command", side_effect=exc), contextlib.redirect_stdout(buf):
                    self.mod.install_tokenless_plugin(self.args)
                hint_lines = [line.strip() for line in buf.getvalue().splitlines() if "ANOLISA_ADAPTER_DIR=" in line]
                expected = f"ANOLISA_ADAPTER_DIR={shlex.quote(str(adapter_dir))} bash {shlex.quote(str(install_script))}"
                self.assertEqual(hint_lines, [expected])
                self.assertEqual(shlex.split(hint_lines[0]), [f"ANOLISA_ADAPTER_DIR={adapter_dir}", "bash", str(install_script)])

    @unittest.skipUnless(os.name == "posix" and os.geteuid() != 0, "Non-root POSIX required for 0000/0400 directory denial")
    def test_real_posix_unsearchable_dirs_fall_through_and_degrade_cleanly(self) -> None:
        home_dir = self.root / "home-posix"
        home_adapter = self._create_home_adapter(home_dir)
        locked_parent, locked_scripts_adapter = self.root / "locked-parent", self.root / "adapter-locked-openclaw"
        locked_adapter = locked_parent / "tokenless"
        self._create_adapter(locked_adapter)
        locked_script = self._create_adapter(locked_scripts_adapter)
        locked_openclaw = locked_scripts_adapter / "openclaw"
        os.chmod(locked_parent, 0o000)
        os.chmod(locked_openclaw, 0o000)
        try:
            expected_fallback = SYSTEM_ADAPTER if SYSTEM_ADAPTER.is_dir() and (SYSTEM_ADAPTER / "manifest.json").is_file() else home_adapter
            with mock.patch.dict(os.environ, {"HOME": str(home_dir), "ANOLISA_TOKENLESS_ADAPTER_DIR": str(locked_adapter)}, clear=False):
                self.assertEqual(self.mod.find_tokenless_adapter_dir(), expected_fallback)
            buf = io.StringIO()
            with mock.patch.dict(os.environ, {"HOME": str(home_dir), "ANOLISA_TOKENLESS_ADAPTER_DIR": str(locked_scripts_adapter)}, clear=False), mock.patch.object(self.mod, "run_command") as run_mock, contextlib.redirect_stdout(buf):
                self.mod.install_tokenless_plugin(self.args)
            run_mock.assert_not_called()
            output = buf.getvalue()
            self.assertTrue(
                f"cannot inspect tokenless install script {locked_script}" in output
                or f"tokenless install script not found: {locked_script}" in output,
                f"Unexpected output: {output!r}",
            )
        finally:
            os.chmod(locked_parent, 0o700)
            os.chmod(locked_openclaw, 0o700)


if __name__ == "__main__":
    unittest.main()
