# SPDX-License-Identifier: Apache-2.0
"""Verify the Hermes reload hint names the shell configs actually updated."""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"
BASH = shutil.which("bash")
PATH_LINE = 'export PATH="$HOME/.local/bin:$PATH"'


def _extract_functions(*names):
    source = SCRIPT.read_text(encoding="utf-8")
    chunks = [source[: source.index("# Helper functions")]]
    for name in names:
        start = source.index(f"{name}() {{")
        chunks.append(source[start : source.index("\n}", start) + 2])
    return "\n".join(chunks) + "\n"


DRIVER = _extract_functions(
    "is_termux",
    "get_command_link_dir",
    "get_command_link_display_dir",
    "setup_path",
    "print_success",
) + r"""
log_info() { printf 'INFO: %s\n' "$*"; }
log_warn() { printf 'WARN: %s\n' "$*"; }
log_success() { printf 'SUCCESS: %s\n' "$*"; }
log_error() { printf 'ERROR: %s\n' "$*"; }
HERMES_PATH_CONFIGS=()
HERMES_PATH_ON_PATH=false
USE_VENV=true
DISTRO="${TEST_DISTRO:-ubuntu}"
HAS_NODE=true
HAS_RIPGREP=true
INSTALL_DIR="$HOME/code"
mkdir -p "$INSTALL_DIR/venv/bin"
printf '#!/bin/sh\nexit 0\n' > "$INSTALL_DIR/venv/bin/hermes"
chmod +x "$INSTALL_DIR/venv/bin/hermes"
setup_path
print_success
"""


def _posix_path(path):
    result = subprocess.run(
        [BASH, "-c", 'cd "$1" && pwd', "_", str(path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=True,
    )
    return result.stdout.strip()


@unittest.skipUnless(BASH, "requires Bash")
class HermesReloadHintTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()

    def _run_driver(self, shell, extra_env=None, include_local_bin=False):
        home = _posix_path(self.home)
        path = "/usr/bin:/bin"
        if include_local_bin:
            path = f"{home}/.local/bin:{path}"
        env = {
            "HOME": home,
            "PATH": path,
            "SHELL": shell,
            "LC_ALL": "C",
        }
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [BASH, "-s"],
            cwd=str(self.home),
            env=env,
            input=DRIVER,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
        )

    def _shell_finds_hermes(self, flags):
        env = {
            "HOME": _posix_path(self.home),
            "PATH": "/usr/bin:/bin",
            "LC_ALL": "C",
        }
        result = subprocess.run(
            [BASH, flags, "command -v hermes || true"],
            cwd=str(self.home),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
        )
        return result.stdout.strip()

    def _assert_path_line(self, *paths):
        for path in paths:
            self.assertTrue(path.is_file(), f"missing shell config: {path.name}")
            self.assertIn(PATH_LINE, path.read_text(encoding="utf-8"))

    def _assert_hint(self, output, expected):
        for line in expected:
            self.assertIn(line, output)

    def test_fresh_bash_home_creates_bashrc_and_hint_sources_it(self):
        result = self._run_driver("/bin/bash")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        bashrc = self.home / ".bashrc"
        profile = self.home / ".profile"
        self._assert_path_line(bashrc, profile)
        self._assert_hint(result.stdout, ("source ~/.bashrc", "source ~/.profile"))
        for flags in ("-ic", "-lc"):
            self.assertTrue(
                self._shell_finds_hermes(flags).endswith("/.local/bin/hermes"),
                f"{flags} Bash must find hermes after install",
            )

    def test_bash_profile_only_home_hint_names_profile_and_creates_bashrc(self):
        profile = self.home / ".bash_profile"
        profile.write_text("export PROFILE_SENTINEL=bash_profile\n", encoding="utf-8")
        result = self._run_driver("/bin/bash")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        bashrc = self.home / ".bashrc"
        self._assert_path_line(profile, bashrc)
        self._assert_hint(result.stdout, ("source ~/.bash_profile", "source ~/.bashrc"))
        for flags in ("-lc", "-ic"):
            self.assertTrue(self._shell_finds_hermes(flags).endswith("/.local/bin/hermes"))

    def test_bash_login_only_home_updates_login_and_bashrc(self):
        login = self.home / ".bash_login"
        login.write_text("export PROFILE_SENTINEL=bash_login\n", encoding="utf-8")
        result = self._run_driver("/bin/bash")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        bashrc = self.home / ".bashrc"
        self._assert_path_line(login, bashrc)
        self.assertIn('case ":$PATH:" in', login.read_text(encoding="utf-8"))
        self._assert_hint(result.stdout, ("source ~/.bash_login", "source ~/.bashrc"))
        for flags in ("-lc", "-ic"):
            self.assertTrue(self._shell_finds_hermes(flags).endswith("/.local/bin/hermes"))
        before = {path: path.read_bytes() for path in (login, bashrc)}
        second = self._run_driver("/bin/bash")
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        for path, content in before.items():
            self.assertEqual(path.read_bytes(), content)

    def test_fresh_bash_home_rerun_is_idempotent(self):
        first = self._run_driver("/bin/bash")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        second = self._run_driver("/bin/bash")
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        for path in (self.home / ".bashrc", self.home / ".profile"):
            self.assertEqual(path.read_text(encoding="utf-8").count(PATH_LINE), 1)
        for hint in ("source ~/.bashrc", "source ~/.profile"):
            self.assertEqual(second.stdout.count(hint), 1)

    def test_zsh_profile_only_home_hint_names_zprofile_and_creates_zshrc(self):
        zprofile = self.home / ".zprofile"
        zprofile.write_text("export ZPROFILE_SENTINEL=1\n", encoding="utf-8")
        result = self._run_driver("/bin/zsh")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        zshrc = self.home / ".zshrc"
        self._assert_path_line(zprofile, zshrc)
        self._assert_hint(result.stdout, ("source ~/.zprofile", "source ~/.zshrc"))

    def test_zsh_fresh_home_creates_zshrc_and_hint(self):
        result = self._run_driver("/bin/zsh")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        zshrc = self.home / ".zshrc"
        self._assert_path_line(zshrc)
        self.assertIn("source ~/.zshrc", result.stdout)
        self.assertFalse((self.home / ".zprofile").exists())

    def test_existing_bashrc_keeps_single_path_entry_and_hint(self):
        bashrc = self.home / ".bashrc"
        bashrc.write_text("# existing bashrc\n", encoding="utf-8")
        result = self._run_driver("/bin/bash")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("source ~/.bashrc", result.stdout)
        second = self._run_driver("/bin/bash")
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        for path in (bashrc, self.home / ".profile"):
            self.assertEqual(path.read_text(encoding="utf-8").count(PATH_LINE), 1)

    def test_fish_config_hint_names_fish_config(self):
        fish = self.home / ".config" / "fish" / "config.fish"
        fish.parent.mkdir(parents=True)
        fish.write_text("# fish\n", encoding="utf-8")
        result = self._run_driver("/usr/bin/fish")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("source ~/.config/fish/config.fish", result.stdout)
        second = self._run_driver("/usr/bin/fish")
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertEqual(
            fish.read_text(encoding="utf-8").count('fish_add_path "$HOME/.local/bin"'),
            1,
        )

    def test_already_on_path_home_does_not_print_missing_source_hint(self):
        result = self._run_driver("/bin/bash", include_local_bin=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("already on PATH", result.stdout)
        self.assertIn("ready to use", result.stdout)
        self.assertNotIn("source ~/.bashrc", result.stdout)
        for path in (self.home / ".bashrc", self.home / ".profile"):
            self.assertFalse(path.exists())

    def test_directory_bashrc_is_skipped_without_blocking(self):
        bashrc = self.home / ".bashrc"
        bashrc.mkdir()
        profile = self.home / ".profile"
        profile.write_text("# profile\n", encoding="utf-8")
        result = self._run_driver("/bin/bash")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("not a regular file", result.stdout)
        self._assert_path_line(profile)
        self.assertIn("source ~/.profile", result.stdout)
        self.assertNotIn("source ~/.bashrc", result.stdout)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "POSIX FIFO required")
    def test_fifo_bashrc_and_fish_config_are_skipped_without_blocking(self):
        for shell, relative, expected in (
            ("/bin/bash", ".bashrc", "source ~/.profile"),
            ("/usr/bin/fish", ".config/fish/config.fish", "not a regular file"),
        ):
            with self.subTest(shell=shell):
                self.setUp()
                fifo = self.home / relative
                fifo.parent.mkdir(parents=True, exist_ok=True)
                os.mkfifo(str(fifo))
                profile = self.home / ".profile"
                profile.write_text("# profile\n", encoding="utf-8")
                result = self._run_driver(shell)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("not a regular file", result.stdout)
                self.assertIn(expected, result.stdout)
                if shell == "/bin/bash":
                    self._assert_path_line(profile)
                    self.assertNotIn("source ~/.bashrc", result.stdout)

    def test_termux_home_reports_native_command_path(self):
        prefix = self.home / "prefix"
        result = self._run_driver(
            "/bin/bash",
            extra_env={
                "TEST_DISTRO": "termux",
                "TERMUX_VERSION": "0.118.0",
                "PREFIX": _posix_path(self.home) + "/prefix",
            },
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("already on PATH in Termux", result.stdout)
        self.assertNotIn("Reload your shell", result.stdout)
        self.assertTrue((prefix / "bin" / "hermes").exists())

    @unittest.skipUnless(os.name == "posix", "POSIX permissions required")
    @unittest.skipIf(
        getattr(os, "geteuid", lambda: -1)() == 0,
        "root can update a read-only fixture",
    )
    def test_read_only_bashrc_is_not_listed_in_reload_hint(self):
        bashrc = self.home / ".bashrc"
        bashrc.write_text("# read-only bashrc\n", encoding="utf-8")
        bashrc.chmod(0o444)
        self.addCleanup(lambda: bashrc.chmod(0o644))
        profile = self.home / ".profile"
        profile.write_text("# profile\n", encoding="utf-8")
        result = self._run_driver("/bin/bash")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self._assert_path_line(profile)
        self.assertIn("source ~/.profile", result.stdout)
        self.assertNotIn("source ~/.bashrc", result.stdout)


if __name__ == "__main__":
    unittest.main()
