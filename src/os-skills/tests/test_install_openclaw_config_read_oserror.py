# SPDX-License-Identifier: Apache-2.0
"""Verify apply_config reports unreadable config paths cleanly without a traceback."""

from __future__ import annotations

import contextlib
import io
import os
import runpy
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


class OpenClawConfigReadOSErrorTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_directory_at_config_path_exits_cleanly_without_traceback(self) -> None:
        config_dir = self.root / "openclaw.json"
        config_dir.mkdir()
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                str(SCRIPT),
                "--config",
                str(config_dir),
                "--api-key",
                "test-key-placeholder",
                "--skip-install-openclaw",
                "--skip-gateway",
                "--skip-preflight",
            ],
            env={"HOME": str(self.root), "PATH": os.defpath, "PYTHONUTF8": "1"},
            capture_output=True,
            check=False,
            encoding="utf-8",
            timeout=30,
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(str(config_dir), result.stderr)
        self.assertIn("Cannot read OpenClaw config", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertTrue(config_dir.is_dir())

    def test_permission_error_reading_config_raises_system_exit_and_releases_lock(self) -> None:
        apply_config = runpy.run_path(str(SCRIPT))["apply_config"]
        config_path = self.root / "openclaw.json"
        config_path.write_text('{"gateway": {"mode": "local"}}', encoding="utf-8")

        with (
            mock.patch.object(Path, "read_bytes", side_effect=PermissionError("denied")),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            with self.assertRaisesRegex(SystemExit, "Cannot read OpenClaw config"):
                apply_config({"plugins": {"allow": ["demo"]}}, config_path)

        # Lock must be released so a subsequent readable call succeeds.
        with contextlib.redirect_stdout(io.StringIO()):
            apply_config({"plugins": {"allow": ["demo"]}}, config_path)
        self.assertIn('"demo"', config_path.read_text(encoding="utf-8"))

    def test_unsearchable_parent_or_stat_permission_error_exits_cleanly(self) -> None:
        apply_config = runpy.run_path(str(SCRIPT))["apply_config"]
        config_path = self.root / "openclaw.json"
        config_path.write_text('{"gateway": {"mode": "local"}}', encoding="utf-8")

        # On unpatched main, config_path.exists() ran before the try block and
        # raised PermissionError from stat() when a parent directory was
        # readable (0400) but not searchable, or when Path.exists/stat failed.
        with (
            mock.patch.object(Path, "exists", side_effect=PermissionError(13, "Permission denied")),
            mock.patch.object(Path, "read_bytes", side_effect=PermissionError(13, "Permission denied")),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            with self.assertRaisesRegex(SystemExit, "Cannot read OpenClaw config"):
                apply_config({"plugins": {"allow": ["demo"]}}, config_path)

        if os.name == "posix" and os.geteuid() != 0:
            locked_dir = self.root / "unsearchable"
            locked_dir.mkdir(mode=0o700)
            locked_cfg = locked_dir / "openclaw.json"
            locked_cfg.write_text('{"gateway": {"mode": "local"}}', encoding="utf-8")
            os.chmod(locked_dir, 0o400)
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    with self.assertRaisesRegex(SystemExit, "Cannot read OpenClaw config"):
                        apply_config({"plugins": {"allow": ["demo"]}}, locked_cfg)
            finally:
                os.chmod(locked_dir, 0o700)

        # Lock must be released so a subsequent readable call succeeds.
        with contextlib.redirect_stdout(io.StringIO()):
            apply_config({"plugins": {"allow": ["demo"]}}, config_path)
        self.assertIn('"demo"', config_path.read_text(encoding="utf-8"))

    def test_write_oserror_after_readable_config_preserves_oserror_and_releases_lock(self) -> None:
        apply_config = runpy.run_path(str(SCRIPT))["apply_config"]
        config_path = self.root / "openclaw.json"
        original = '{"gateway": {"mode": "local"}}'
        config_path.write_text(original, encoding="utf-8")
        backup_dir = self.root / "openclaw.json.bak"
        backup_dir.mkdir()

        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(OSError):
                apply_config({"plugins": {"allow": ["demo"]}}, config_path)

        self.assertEqual(config_path.read_text(encoding="utf-8"), original)
        self.assertTrue(backup_dir.is_dir())
        self.assertEqual(set(self.root.iterdir()), {config_path, backup_dir})

        # Lock must be released so a subsequent write succeeds once the path is fixed.
        backup_dir.rmdir()
        with contextlib.redirect_stdout(io.StringIO()):
            apply_config({"plugins": {"allow": ["demo"]}}, config_path)
        self.assertIn('"demo"', config_path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
