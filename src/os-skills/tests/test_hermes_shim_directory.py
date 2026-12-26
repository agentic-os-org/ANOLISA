# SPDX-License-Identifier: Apache-2.0
"""setup_path must not link inside a directory at ~/.local/bin/hermes.

ln -sfn treats an existing directory as a destination directory, so a real
directory at ~/.local/bin/hermes made the installer create
~/.local/bin/hermes/hermes and still log "Symlinked hermes" and "hermes
command ready". The hermes command stayed a directory and could not run.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "install-hermes"
    / "scripts"
    / "install.sh"
)
SETUP_PATH = re.search(
    r"(?ms)^setup_path\(\) \{.*?^\}\n", SCRIPT.read_text(encoding="utf-8")
).group()
DRIVER = "set -e\n" + SETUP_PATH + r"""
USE_VENV=true
DISTRO="${DISTRO:-ubuntu}"
INSTALL_DIR="$HOME/code"
get_command_link_dir() {
    if [ "$DISTRO" = "termux" ]; then
        printf '%s\n' "$PREFIX/bin"
    else
        printf '%s\n' "$HOME/.local/bin"
    fi
}
get_command_link_display_dir() { get_command_link_dir; }
log_info() { printf 'INFO %s\n' "$*"; }
log_success() { printf 'OK %s\n' "$*"; }
log_warn() { printf 'WARN %s\n' "$*"; }
log_error() { printf 'ERR %s\n' "$*"; }
setup_path
printf 'REACHED_AFTER_SETUP_PATH\n'
"""


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "POSIX bash required")
class HermesShimDirectoryTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        self.hermes_bin = self.home / "code" / "venv" / "bin" / "hermes"
        self.hermes_bin.parent.mkdir(parents=True)
        self.hermes_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.hermes_bin.chmod(0o755)
        self.bashrc = self.home / ".bashrc"
        self.bashrc.write_text("# existing bashrc\n", encoding="utf-8")

    def _run(self, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        env = {
            "HOME": str(self.home),
            "PATH": "/usr/bin:/bin",
            "SHELL": "/bin/bash",
            "LC_ALL": "C",
        }
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            ["/bin/bash", "-c", DRIVER],
            env=env,
            cwd=self.home,
            text=True,
            capture_output=True,
            timeout=15,
        )

    def _shim_dir(self) -> Path:
        shim = self.home / ".local" / "bin" / "hermes"
        shim.mkdir(parents=True)
        (shim / "keep.txt").write_text("keep me\n", encoding="utf-8")
        return shim

    def test_directory_at_shim_path_is_not_replaced_or_nested(self) -> None:
        shim = self._shim_dir()
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("REACHED_AFTER_SETUP_PATH", result.stdout)
        self.assertIn("is a directory", result.stdout)
        self.assertNotIn("Symlinked hermes", result.stdout)
        self.assertNotIn("hermes command ready", result.stdout)
        self.assertTrue(shim.is_dir())
        self.assertFalse(shim.is_symlink())
        self.assertFalse(any(entry.is_symlink() for entry in shim.iterdir()))
        self.assertEqual((shim / "keep.txt").read_text(encoding="utf-8"), "keep me\n")

    def test_directory_at_shim_path_leaves_shell_config_unchanged(self) -> None:
        self._shim_dir()
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.bashrc.read_text(encoding="utf-8"), "# existing bashrc\n")

    def test_symlink_to_directory_at_shim_path_is_replaced(self) -> None:
        target_dir = self.home / "decoy"
        target_dir.mkdir()
        link_dir = self.home / ".local" / "bin"
        link_dir.mkdir(parents=True)
        shim = link_dir / "hermes"
        shim.symlink_to(target_dir)
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Symlinked hermes", result.stdout)
        self.assertTrue(shim.is_symlink())
        self.assertEqual(shim.resolve(), self.hermes_bin.resolve())
        self.assertFalse((target_dir / "hermes").exists())

    def test_regular_file_at_shim_path_is_replaced(self) -> None:
        link_dir = self.home / ".local" / "bin"
        link_dir.mkdir(parents=True)
        shim = link_dir / "hermes"
        shim.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Symlinked hermes", result.stdout)
        self.assertTrue(shim.is_symlink())
        self.assertEqual(shim.resolve(), self.hermes_bin.resolve())

    def test_directory_at_termux_shim_path_is_not_nested(self) -> None:
        prefix = self.home / "com.termux" / "files" / "usr"
        shim = prefix / "bin" / "hermes"
        shim.mkdir(parents=True)
        result = self._run(
            {"DISTRO": "termux", "PREFIX": str(prefix), "TERMUX_VERSION": "0.118.0"}
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("is a directory", result.stdout)
        self.assertNotIn("Symlinked hermes", result.stdout)
        self.assertTrue(shim.is_dir())
        self.assertFalse(any(entry.is_symlink() for entry in shim.iterdir()))


if __name__ == "__main__":
    unittest.main()
