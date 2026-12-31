#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""setup_path must not abort when a shell config file is read-only.

A read-only ~/.bashrc (or .profile / fish config) made the append fail under
`set -e`, so the installer stopped before copy_config_templates,
run_setup_wizard and maybe_start_gateway ran.
"""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

INSTALLER = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"
SETUP_PATH = re.search(
    r"(?ms)^setup_path\(\) \{.*?^\}\n", INSTALLER.read_text(encoding="utf-8")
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
setup_path
printf 'REACHED_AFTER_SETUP_PATH\n'
"""
PATH_LINE = 'export PATH="$HOME/.local/bin:$PATH"'

HOSTILE_DRIVER = "set -e\n" + SETUP_PATH + r"""
USE_VENV=true
DISTRO=ubuntu
INSTALL_DIR="$INSTALL_DIR_FOR_TEST"
get_command_link_dir() { printf '%s\n' "$LINK_DIR_FOR_TEST"; }
get_command_link_display_dir() { get_command_link_dir; }
log_info() { printf 'INFO %s\n' "$*"; }
log_success() { printf 'OK %s\n' "$*"; }
log_warn() { printf 'WARN %s\n' "$*"; }
setup_path
printf 'REACHED_AFTER_SETUP_PATH\n'
"""


@unittest.skipIf(os.name != "posix", "POSIX shell config semantics required")
class ReadOnlyShellConfigTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        self.env = {"HOME": str(self.home), "PATH": "/usr/bin:/bin", "SHELL": "/bin/bash", "LC_ALL": "C"}
        self.executable("code/venv/bin/hermes")
        self._readonly = []

    def executable(self, relative):
        path = self.home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        path.chmod(0o755)

    def script(self, relative, body, mode=0o644):
        path = self.home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
        path.chmod(mode)
        if not mode & 0o200:
            self._readonly.append(path)
        return path

    def tearDown(self):
        for path in self._readonly:
            try:
                path.chmod(0o644)
            except OSError:
                pass

    def install(self, extra_env=None):
        env = dict(self.env)
        env.update(extra_env or {})
        return subprocess.run(
            ["/bin/bash", "-c", DRIVER], env=env, cwd=self.home,
            text=True, capture_output=True, timeout=15,
        )

    @unittest.skipIf(os.geteuid() == 0, "root can write read-only fixtures")
    def test_read_only_bashrc_still_updates_profile(self):
        bashrc = self.script(".bashrc", "alias ll='ls -l'\n", 0o444)
        profile = self.script(".profile", "export PROFILE_SENTINEL=profile\n")
        before = bashrc.read_bytes()
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("REACHED_AFTER_SETUP_PATH", result.stdout)
        self.assertIn("WARN Could not update", result.stdout)
        self.assertEqual(bashrc.read_bytes(), before)
        self.assertIn(PATH_LINE, profile.read_text(encoding="utf-8"))

    @unittest.skipIf(os.geteuid() == 0, "root can write read-only fixtures")
    def test_read_only_profile_is_skipped_but_bashrc_is_updated(self):
        bashrc = self.script(".bashrc", "# bashrc\n")
        profile = self.script(".profile", "# profile\n", 0o444)
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("REACHED_AFTER_SETUP_PATH", result.stdout)
        self.assertIn("WARN Could not update", result.stdout)
        self.assertIn(PATH_LINE, bashrc.read_text(encoding="utf-8"))
        self.assertEqual(profile.read_text(encoding="utf-8"), "# profile\n")

    @unittest.skipIf(os.geteuid() == 0, "root can write read-only fixtures")
    def test_all_configs_read_only_warns_but_does_not_abort(self):
        bashrc = self.script(".bashrc", "# bashrc\n", 0o444)
        profile = self.script(".profile", "# profile\n", 0o444)
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("REACHED_AFTER_SETUP_PATH", result.stdout)
        self.assertIn("Could not update any shell config", result.stdout)
        self.assertIn(PATH_LINE, result.stdout)
        self.assertEqual(bashrc.read_text(encoding="utf-8"), "# bashrc\n")
        self.assertEqual(profile.read_text(encoding="utf-8"), "# profile\n")

    @unittest.skipIf(os.geteuid() == 0, "root can write read-only fixtures")
    def test_read_only_fish_config_warns_but_does_not_abort(self):
        fish = self.script(".config/fish/config.fish", "# fish\n", 0o444)
        result = self.install({"SHELL": "/usr/bin/fish"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("REACHED_AFTER_SETUP_PATH", result.stdout)
        self.assertIn("WARN Could not update", result.stdout)
        self.assertEqual(fish.read_text(encoding="utf-8"), "# fish\n")

    def test_writable_bashrc_gets_path_line_without_warning(self):
        bashrc = self.script(".bashrc", "# bashrc\n")
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("Could not update", result.stdout)
        self.assertIn(PATH_LINE, bashrc.read_text(encoding="utf-8"))

    def _hostile_home_env(self, shell):
        blocker = self.home / "blocker"
        blocker.write_text("not a directory\n", encoding="utf-8")
        install_dir = self.home / "install"
        (install_dir / "venv/bin").mkdir(parents=True)
        hermes = install_dir / "venv/bin/hermes"
        hermes.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        hermes.chmod(0o755)
        link_dir = self.home / "linkdir"
        link_dir.mkdir()
        env = dict(self.env)
        env.update({
            "HOME": str(blocker / "home"),
            "INSTALL_DIR_FOR_TEST": str(install_dir),
            "LINK_DIR_FOR_TEST": str(link_dir),
            "SHELL": shell,
        })
        return env

    def _run_hostile(self, shell):
        return subprocess.run(
            ["/bin/bash", "-c", HOSTILE_DRIVER], env=self._hostile_home_env(shell),
            cwd=self.home, text=True, capture_output=True, timeout=15,
        )

    def test_invalid_home_for_zshrc_warns_but_does_not_abort(self):
        result = self._run_hostile("/bin/zsh")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("REACHED_AFTER_SETUP_PATH", result.stdout)
        self.assertIn("WARN Could not create ~/.zshrc", result.stdout)

    def test_invalid_home_for_fish_config_warns_but_does_not_abort(self):
        result = self._run_hostile("/usr/bin/fish")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("REACHED_AFTER_SETUP_PATH", result.stdout)
        self.assertIn("WARN Could not update", result.stdout)

    def test_invalid_home_for_bash_profile_warns_but_does_not_abort(self):
        result = self._run_hostile("/bin/bash")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("REACHED_AFTER_SETUP_PATH", result.stdout)
        self.assertIn("WARN Could not create", result.stdout)
        self.assertIn("Could not update any shell config", result.stdout)
        self.assertIn(PATH_LINE, result.stdout)


if __name__ == "__main__":
    unittest.main()
