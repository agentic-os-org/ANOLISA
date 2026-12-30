# SPDX-License-Identifier: Apache-2.0
"""Regression tests for ``--config`` path validation in ``install_openclaw.py`` (#14303).

Verifies that blank/whitespace-only, NUL-containing, trailing-separator, and directory-target
(``.``, ``..``, ``~``) ``--config`` values fail fast with ``SystemExit`` before precheck,
preflight, directory creation, locking, or ``--dry-run`` output, while valid paths containing
internal spaces or tilde prefixes continue to resolve and write cleanly.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "ai" / "install-openclaw" / "scripts" / "install_openclaw.py"


def _load_installer():
    spec = importlib.util.spec_from_file_location("install_openclaw_config_path_validation", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class TestInstallOpenClawConfigPathValidation(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.installer = _load_installer()

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="openclaw-cfg-path-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _run_main(self, *extra_argv: str, cwd: Path | None = None) -> None:
        argv = [
            "install_openclaw.py", "--api-key", "placeholder-config-path-key",
            "--skip-preflight", "--skip-install-openclaw", "--skip-gateway", *extra_argv,
        ]
        prev_cwd = Path.cwd()
        if cwd is not None:
            os.chdir(cwd)
            self.addCleanup(os.chdir, prev_cwd)
        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch.object(self.installer, "dependency_precheck", side_effect=AssertionError("precheck must not run")),
            mock.patch.object(self.installer, "preflight_model_call", side_effect=AssertionError("preflight must not run")),
            redirect_stdout(io.StringIO()),
        ):
            self.installer.main()

    def test_blank_and_whitespace_config_paths_fail_fast_without_creating_cwd_files(self) -> None:
        work_dir = self.root / "blank-cwd"
        work_dir.mkdir()
        for raw in ("", "   ", "\t\n "):
            for dry_run in (False, True):
                with self.subTest(raw=raw, dry_run=dry_run):
                    with self.assertRaises(SystemExit) as direct_err:
                        self.installer.resolved_config_path(types.SimpleNamespace(config=raw))
                    self.assertIn("Invalid --config path", str(direct_err.exception), "resolved_config_path must report Invalid --config path")
                    self.assertIn("empty or whitespace-only", str(direct_err.exception), "blank path error must explain whitespace rejection")
                    extra = ["--config", raw, "--dry-run"] if dry_run else ["--config", raw]
                    with self.assertRaises(SystemExit) as main_err:
                        self._run_main(*extra, cwd=work_dir)
                    self.assertIn("empty or whitespace-only", str(main_err.exception), "main() must reject blank --config even under --dry-run")
                    self.assertEqual(list(work_dir.iterdir()), [], f"must not create literal {raw!r} file in working directory")

    def test_nul_byte_config_paths_raise_system_exit_not_unhandled_value_error(self) -> None:
        for bad_path in (f"{self.root}/a\x00b/openclaw.json", f"{self.root}/a\x00b", "\x00"):
            for dry_run in (False, True):
                with self.subTest(bad_path=bad_path, dry_run=dry_run):
                    with self.assertRaises(SystemExit) as direct_err:
                        self.installer.resolved_config_path(types.SimpleNamespace(config=bad_path))
                    self.assertIn("NUL bytes", str(direct_err.exception), "resolved_config_path must reject embedded NUL bytes cleanly")
                    self.assertNotIn("\x00", str(direct_err.exception), "diagnostic must not echo raw NUL bytes")
                    with self.assertRaises(SystemExit) as apply_err:
                        self.installer.apply_config({"gateway": {"port": 18789}}, bad_path, dry_run=dry_run)
                    self.assertIn("NUL bytes", str(apply_err.exception), "apply_config must reject raw NUL paths before locking or writing")
                    extra = ["--config", bad_path, "--dry-run"] if dry_run else ["--config", bad_path]
                    with self.assertRaises(SystemExit) as main_err:
                        self._run_main(*extra)
                    self.assertIn("NUL bytes", str(main_err.exception), "main() must reject NUL --config with SystemExit")

    def test_trailing_separator_and_directory_segments_rejected_without_creating_files(self) -> None:
        existing_file = self.root / "existing.json"
        existing_file.write_text('{"gateway":{"port":18789}}', encoding="utf-8")
        bad_paths = (
            f"{self.root / 'cfgdir'}{os.sep}", f"{self.root / 'cfgdir'}{os.sep}{os.sep}",
            f"{existing_file}{os.sep}", os.sep, ".", "..", f"{self.root}{os.sep}.",
            f"{self.root}{os.sep}..", "~", "~/", "~/.", "~/..", "~/cfgdir/",
        )
        for bad_path in bad_paths:
            for dry_run in (False, True):
                with self.subTest(bad_path=bad_path, dry_run=dry_run):
                    with self.assertRaises(SystemExit) as direct_err:
                        self.installer.resolved_config_path(types.SimpleNamespace(config=bad_path))
                    self.assertIn("not a directory", str(direct_err.exception), f"resolved_config_path must reject directory target {bad_path!r}")
                    extra = ["--config", bad_path, "--dry-run"] if dry_run else ["--config", bad_path]
                    with self.assertRaises(SystemExit) as main_err:
                        self._run_main(*extra)
                    self.assertIn("not a directory", str(main_err.exception), f"main() must reject directory target {bad_path!r}")
        self.assertFalse((self.root / "cfgdir").exists(), "trailing separator must not create a regular file named cfgdir")
        self.assertEqual(existing_file.read_text(encoding="utf-8"), '{"gateway":{"port":18789}}')

    def test_valid_paths_with_internal_spaces_default_tilde_and_cli_dry_run_guard(self) -> None:
        home_dir, spaced_target = self.root / "user home", self.root / "my dir" / "openclaw config.json"
        home_dir.mkdir()
        with mock.patch.dict(os.environ, {"HOME": str(home_dir)}):
            default_resolved = self.installer.resolved_config_path(types.SimpleNamespace(config="~/.openclaw/openclaw.json"))
            self.assertEqual(default_resolved, home_dir / ".openclaw" / "openclaw.json")
            self.assertEqual(self.installer.expand_config_path("~"), home_dir, "non-config expand_config_path('~') must remain intact")
        self.assertEqual(self.installer.resolved_config_path(types.SimpleNamespace(config=str(spaced_target))), spaced_target)
        with redirect_stdout(io.StringIO()):
            self.installer.apply_config({"gateway": {"port": 18789}}, spaced_target)
        self.assertEqual(json.loads(spaced_target.read_text(encoding="utf-8"))["gateway"]["port"], 18789)
        for bad_cli_path in ("", "   ", f"{self.root / 'cli-dir'}{os.sep}"):
            proc = subprocess.run(
                [sys.executable, "-I", "-B", str(SCRIPT), "--dry-run", "--config", bad_cli_path],
                cwd=str(self.root), capture_output=True, text=True, encoding="utf-8", check=False, timeout=15,
            )
            self.assertNotEqual(proc.returncode, 0, f"CLI --dry-run must fail for {bad_cli_path!r}: {proc.stdout}{proc.stderr}")
            self.assertIn("Invalid --config path", proc.stderr)
            self.assertNotIn("Traceback", proc.stderr)
        self.assertFalse((self.root / "cli-dir").exists(), "CLI trailing-separator rejection must not create regular file")


if __name__ == "__main__":
    unittest.main()
