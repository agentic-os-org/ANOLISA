# SPDX-License-Identifier: Apache-2.0
"""setup_path must warn and continue when ~/.local/bin cannot hold the shim.

mkdir -p and ln -sfn ran unguarded under set -e, so a regular file or dangling
symlink at ~/.local/bin, or a read-only ~/.local/bin, aborted the installer
right after the Python install and skipped config templates, the gateway and
the tokenless plugin.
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
DISTRO=ubuntu
INSTALL_DIR="$HOME/code"
get_command_link_dir() { printf '%s\n' "$HOME/.local/bin"; }
get_command_link_display_dir() { get_command_link_dir; }
log_info() { printf 'INFO %s\n' "$*"; }
log_success() { printf 'OK %s\n' "$*"; }
log_warn() { printf 'WARN %s\n' "$*"; }
log_error() { printf 'ERR %s\n' "$*"; }
setup_path
printf 'REACHED_AFTER_SETUP_PATH\n'
"""


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "POSIX bash required")
class HermesLocalBinNotDirectoryTests(unittest.TestCase):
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
        self.local = self.home / ".local"
        self.local.mkdir()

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

    def test_regular_file_at_local_bin_warns_and_continues(self) -> None:
        blocker = self.local / "bin"
        blocker.write_text("not a directory\n", encoding="utf-8")
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("REACHED_AFTER_SETUP_PATH", result.stdout)
        self.assertIn("Could not create", result.stdout)
        self.assertNotIn("Symlinked hermes", result.stdout)
        self.assertEqual(blocker.read_text(encoding="utf-8"), "not a directory\n")
        self.assertEqual([entry.name for entry in self.local.iterdir()], ["bin"])

    def test_dangling_symlink_at_local_bin_warns_and_continues(self) -> None:
        blocker = self.local / "bin"
        blocker.symlink_to(self.home / "missing-dir")
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("REACHED_AFTER_SETUP_PATH", result.stdout)
        self.assertIn("Could not create", result.stdout)
        self.assertTrue(blocker.is_symlink())
        self.assertEqual(os.readlink(blocker), str(self.home / "missing-dir"))
        self.assertEqual([entry.name for entry in self.local.iterdir()], ["bin"])

    @unittest.skipIf(os.geteuid() == 0, "root can write read-only fixtures")
    def test_read_only_local_bin_warns_and_continues(self) -> None:
        link_dir = self.local / "bin"
        link_dir.mkdir()
        link_dir.chmod(0o555)
        self.addCleanup(link_dir.chmod, 0o755)
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("REACHED_AFTER_SETUP_PATH", result.stdout)
        self.assertIn("Could not link", result.stdout)
        self.assertEqual([entry.name for entry in link_dir.iterdir()], [])

    def test_writable_local_bin_still_links_and_updates_bashrc(self) -> None:
        link_dir = self.local / "bin"
        link_dir.mkdir()
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Symlinked hermes", result.stdout)
        self.assertIn("hermes command ready", result.stdout)
        shim = link_dir / "hermes"
        self.assertTrue(shim.is_symlink())
        self.assertEqual(shim.resolve(), self.hermes_bin.resolve())
        self.assertIn(
            'export PATH="$HOME/.local/bin:$PATH"',
            self.bashrc.read_text(encoding="utf-8"),
        )
        self.assertEqual([entry.name for entry in link_dir.iterdir()], ["hermes"])

    def test_symlink_to_directory_local_bin_still_links(self) -> None:
        target = self.home / "dotfiles-bin"
        target.mkdir()
        (self.local / "bin").symlink_to(target, target_is_directory=True)
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Symlinked hermes", result.stdout)
        shim = target / "hermes"
        self.assertTrue(shim.is_symlink())
        self.assertEqual(shim.resolve(), self.hermes_bin.resolve())
        self.assertEqual([entry.name for entry in target.iterdir()], ["hermes"])


if __name__ == "__main__":
    unittest.main()
