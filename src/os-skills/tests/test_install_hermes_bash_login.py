# SPDX-License-Identifier: Apache-2.0
"""Exercise setup_path after a synthetic installation, then start Bash."""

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
log_info() { :; }
log_success() { :; }
log_warn() { printf '%s\n' "$*"; }
setup_path
"""
PROBE = r"""
printf '%s\n' "$HOME" "${PROFILE_SENTINEL-}" "$PATH"
command -v hermes || printf '\n'
command -v b01-path-probe || printf '\n'
"""


class BashLoginPathTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        self.env = {
            "HOME": str(self.home),
            "PATH": "/usr/bin:/bin",
            "SHELL": "/bin/bash",
            "LC_ALL": "C",
        }
        self.executable("code/venv/bin/hermes")

    def executable(self, relative):
        path = self.home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        path.chmod(0o755)

    def script(self, relative, body):
        path = self.home / relative
        path.write_text(body, encoding="utf-8")
        return path

    def install(self):
        result = subprocess.run(
            ["/bin/bash", "-c", DRIVER], env=self.env, cwd=self.home,
            text=True, capture_output=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def login(self):
        result = subprocess.run(
            ["/bin/bash", "-lc", PROBE], env=self.env, cwd=self.home,
            text=True, capture_output=True, timeout=10, check=True,
        )
        home, sentinel, path, hermes, other = result.stdout.splitlines()
        self.assertEqual(Path(home), self.home, "system profile changed fixture HOME")
        self.assertEqual(hermes, str(self.home / ".local/bin/hermes"))
        return sentinel, path.split(":"), other

    def test_fresh_home_persists_hermes(self):
        self.install()
        self.login()

    def test_fresh_home_interactive_shell_finds_hermes(self):
        self.install()
        for name in (".bashrc", ".profile"):
            self.assertTrue((self.home / name).is_file(), name)
        result = subprocess.run(
            ["/bin/bash", "-ic", "command -v hermes"],
            env=self.env, cwd=self.home, text=True, capture_output=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(str(self.home / ".local/bin/hermes"), result.stdout.splitlines())

    def test_fresh_install_leaves_higher_precedence_login_files_available(self):
        self.install()
        self.assertFalse((self.home / ".bash_profile").exists())
        self.assertFalse((self.home / ".bash_login").exists())

    def test_fallback_profile_keeps_an_existing_bin_directory_in_place(self):
        self.install()
        preferred = self.home / "preferred/bin"
        local_bin = self.home / ".local/bin"
        start_path = f"{preferred}:{local_bin}:/usr/bin:/bin"
        actual = subprocess.check_output(
            ["/bin/bash", "-c", 'if [ -f "$HOME/.profile" ]; then . "$HOME/.profile"; fi; echo "$PATH"'],
            env=dict(self.env, PATH=start_path), cwd=self.home, text=True, timeout=10,
        )
        self.assertEqual(actual.strip(), start_path)

    def test_home_only_with_bashrc_persists_hermes_for_login(self):
        self.script(".bashrc", "export PROFILE_SENTINEL=loaded-by-interactive-bash\n")
        self.install()
        self.login()

    def test_existing_bash_login_adds_path_without_shadowing(self):
        self.script(".bash_login", "export PROFILE_SENTINEL=bash_login\n")
        self.install()
        before = (self.home / ".bash_login").read_bytes()
        self.install()
        self.assertEqual((self.home / ".bash_login").read_bytes(), before)
        self.assertEqual(self.login()[0], "bash_login")
        self.assertFalse((self.home / ".bash_profile").exists())

    def test_profile_still_supplies_login_settings(self):
        self.script(".profile", "export PROFILE_SENTINEL=profile\n")
        self.install()
        self.assertEqual(self.login()[0], "profile")
        self.assertFalse((self.home / ".bash_profile").exists())

    def test_bash_profile_still_supplies_login_settings(self):
        self.script(".bash_profile", "export PROFILE_SENTINEL=bash_profile\n")
        self.script(".bash_login", "export PROFILE_SENTINEL=bash_login\n")
        self.install()
        self.assertEqual(self.login()[0], "bash_profile")

    def test_login_sourcing_profile_preserves_existing_path_precedence(self):
        self.script(".profile", "export PROFILE_SENTINEL=profile\n")
        self.script(
            ".bash_login",
            '. "$HOME/.profile"\nexport PATH="$HOME/preferred/bin:$PATH"\n',
        )
        self.executable(".local/bin/b01-path-probe")
        self.executable("preferred/bin/b01-path-probe")
        self.install()
        sentinel, paths, other = self.login()
        self.assertEqual(sentinel, "profile")
        self.assertEqual(other, str(self.home / "preferred/bin/b01-path-probe"))
        self.assertEqual(paths.count(str(self.home / ".local/bin")), 1)

    @unittest.skipIf(os.geteuid() == 0, "root can update a read-only fixture")
    def test_read_only_bash_login_keeps_working_through_profile(self):
        self.script(".profile", "export PROFILE_SENTINEL=profile\n")
        login = self.script(".bash_login", '. "$HOME/.profile"\n')
        before = login.read_bytes()
        login.chmod(0o444)
        self.install()
        self.assertEqual(login.read_bytes(), before)
        self.assertEqual(self.login()[0], "profile")
        self.assertFalse((self.home / ".bash_profile").exists())

    @unittest.skipIf(os.geteuid() == 0, "root can update a read-only fixture")
    def test_read_only_bashrc_keeps_working_through_profile(self):
        self.script(".profile", "export PROFILE_SENTINEL=profile\n")
        bashrc = self.script(".bashrc", "export PROFILE_SENTINEL=bashrc\n")
        before = bashrc.read_bytes()
        bashrc.chmod(0o444)
        self.install()
        self.assertEqual(bashrc.read_bytes(), before)
        self.assertIn('export PATH="$HOME/.local/bin:$PATH"', (self.home / ".profile").read_text(encoding="utf-8"))
        self.login()

    def test_no_venv_python_sibling_persists_hermes_for_login(self):
        (self.home / "code/venv/bin/hermes").unlink()
        self.executable("managed/bin/python3.11")
        self.executable("managed/bin/hermes")
        no_venv_driver = DRIVER.replace("USE_VENV=true", "USE_VENV=false").replace(
            'INSTALL_DIR="$HOME/code"', 'INSTALL_DIR="$HOME/code"\nPYTHON_PATH="$HOME/managed/bin/python3.11"'
        )
        result = subprocess.run(["/bin/bash", "-c", no_venv_driver], env=self.env, cwd=self.home, text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.home / ".local/bin/hermes").resolve(), (self.home / "managed/bin/hermes").resolve())
        self.login()


if __name__ == "__main__":
    unittest.main()
