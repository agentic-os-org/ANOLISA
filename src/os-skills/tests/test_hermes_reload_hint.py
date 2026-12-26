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
ZSH = shutil.which("zsh")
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

    def _extract_source_hints(self, output):
        return [
            line.strip()
            for line in output.splitlines()
            if line.strip().startswith("source ")
        ]

    def _run_shell_cmd(self, shell_bin, args, extra_env=None):
        env = {
            "HOME": _posix_path(self.home),
            "PATH": "/usr/bin:/bin",
            "LC_ALL": "C",
        }
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [shell_bin, *args],
            cwd=str(self.home),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
        )

    def test_zsh_custom_zdotdir_updates_active_configs_and_hint(self):
        external_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(external_tmp.cleanup)
        external_zdot = Path(external_tmp.name).resolve() / "ext-zsh"

        cases = (
            ("inside_home", True, ""),
            ("outside_home_trailing_slash", False, "/"),
        )
        for label, inside_home, suffix in cases:
            with self.subTest(case=label):
                self.setUp()
                if inside_home:
                    zdot_dir = self.home / ".config" / "zsh"
                else:
                    zdot_dir = external_zdot
                    if zdot_dir.exists():
                        shutil.rmtree(zdot_dir)
                zdot_dir.mkdir(parents=True, exist_ok=True)
                if inside_home:
                    expected_hints = (
                        "source ~/.config/zsh/.zshrc",
                        "source ~/.config/zsh/.zprofile",
                    )
                else:
                    expected_hints = (
                        f"source {_posix_path(zdot_dir)}/.zshrc",
                        f"source {_posix_path(zdot_dir)}/.zprofile",
                    )
                custom_zshrc = zdot_dir / ".zshrc"
                custom_zprofile = zdot_dir / ".zprofile"
                custom_zshrc.write_text("export CUSTOM_ZSHRC_MARKER=loaded\n", encoding="utf-8")
                custom_zprofile.write_text("export CUSTOM_ZPROFILE_MARKER=loaded\n", encoding="utf-8")

                home_zshrc = self.home / ".zshrc"
                home_zprofile = self.home / ".zprofile"
                home_zshrc.write_text("# untouched home zshrc\n", encoding="utf-8")
                home_zprofile.write_text("# untouched home zprofile\n", encoding="utf-8")

                zdot_env = _posix_path(zdot_dir) + suffix
                result = self._run_driver("/bin/zsh", extra_env={"ZDOTDIR": zdot_env})
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

                self._assert_path_line(custom_zshrc, custom_zprofile)
                self.assertTrue(
                    custom_zshrc.read_text(encoding="utf-8").startswith("export CUSTOM_ZSHRC_MARKER=loaded\n")
                )
                self.assertTrue(
                    custom_zprofile.read_text(encoding="utf-8").startswith("export CUSTOM_ZPROFILE_MARKER=loaded\n")
                )
                self.assertEqual(home_zshrc.read_text(encoding="utf-8"), "# untouched home zshrc\n")
                self.assertEqual(home_zprofile.read_text(encoding="utf-8"), "# untouched home zprofile\n")
                self._assert_hint(result.stdout, expected_hints)
                self.assertNotIn("source ~/.zshrc", result.stdout)
                self.assertNotIn("source ~/.zprofile", result.stdout)

                # Second run (with trailing slash) must stay byte-for-byte idempotent.
                before = {p: p.read_bytes() for p in (custom_zshrc, custom_zprofile)}
                second = self._run_driver(
                    "/bin/zsh",
                    extra_env={"ZDOTDIR": _posix_path(zdot_dir) + "/"},
                )
                self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
                for path, content in before.items():
                    self.assertEqual(path.read_bytes(), content)
                    self.assertEqual(path.read_text(encoding="utf-8").count(PATH_LINE), 1)

                if ZSH:
                    interactive = self._run_shell_cmd(
                        ZSH,
                        ["-dic", 'printf "%s|%s\\n" "${CUSTOM_ZSHRC_MARKER:-}" "$(command -v hermes || true)"'],
                        extra_env={"ZDOTDIR": _posix_path(zdot_dir)},
                    )
                    self.assertEqual(interactive.returncode, 0, interactive.stdout + interactive.stderr)
                    self.assertRegex(
                        interactive.stdout.strip(),
                        r"^loaded\|.*/\.local/bin/hermes$",
                    )
                    login = self._run_shell_cmd(
                        ZSH,
                        ["-dl", "-c", 'printf "%s|%s\\n" "${CUSTOM_ZPROFILE_MARKER:-}" "$(command -v hermes || true)"'],
                        extra_env={"ZDOTDIR": _posix_path(zdot_dir)},
                    )
                    self.assertEqual(login.returncode, 0, login.stdout + login.stderr)
                    self.assertRegex(
                        login.stdout.strip(),
                        r"^loaded\|.*/\.local/bin/hermes$",
                    )

    def test_zsh_missing_custom_zdotdir_is_created_with_zshrc(self):
        home_zshrc = self.home / ".zshrc"
        home_zshrc.write_text("# untouched home zshrc\n", encoding="utf-8")
        zdot_dir = self.home / ".config" / "zsh-fresh"
        zdot_env = f"{_posix_path(self.home)}/.config/zsh-fresh"

        result = self._run_driver("/bin/zsh", extra_env={"ZDOTDIR": zdot_env})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        custom_zshrc = zdot_dir / ".zshrc"
        self._assert_path_line(custom_zshrc)
        self.assertEqual(home_zshrc.read_text(encoding="utf-8"), "# untouched home zshrc\n")
        self.assertIn("source ~/.config/zsh-fresh/.zshrc", result.stdout)
        self.assertNotIn("source ~/.zshrc", result.stdout)

        if ZSH:
            probe = self._run_shell_cmd(
                ZSH,
                ["-dic", "command -v hermes || true"],
                extra_env={"ZDOTDIR": zdot_env},
            )
            self.assertEqual(probe.returncode, 0, probe.stdout + probe.stderr)
            self.assertTrue(probe.stdout.strip().endswith("/.local/bin/hermes"))

    def test_zsh_zdotdir_with_spaces_and_quotes_prints_runnable_reload_hint(self):
        external_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(external_tmp.cleanup)
        external_root = Path(external_tmp.name).resolve()

        cases = (
            ("inside_home_spaces_and_quote", True, "my zsh's dir"),
            ("outside_home_spaces", False, "ext zsh dir"),
        )
        for label, inside_home, dirname in cases:
            with self.subTest(case=label):
                self.setUp()
                base = self.home if inside_home else external_root
                zdot_dir = base / dirname
                if zdot_dir.exists():
                    shutil.rmtree(zdot_dir)
                zdot_dir.mkdir(parents=True)
                custom_zshrc = zdot_dir / ".zshrc"
                custom_zshrc.write_text("export SPACE_MARKER=ok\n", encoding="utf-8")

                zdot_env = _posix_path(zdot_dir)
                result = self._run_driver("/bin/zsh", extra_env={"ZDOTDIR": zdot_env})
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self._assert_path_line(custom_zshrc)
                self.assertFalse((self.home / ".zshrc").exists())

                hints = self._extract_source_hints(result.stdout)
                self.assertEqual(len(hints), 1, result.stdout)
                hint = hints[0]

                # The printed source command must execute cleanly in Bash and Zsh.
                shells = [(BASH, ["--noprofile", "--norc", "-c"])]
                if ZSH:
                    shells.append((ZSH, ["-df", "-c"]))
                for shell_bin, prefix_args in shells:
                    run = self._run_shell_cmd(
                        shell_bin,
                        [*prefix_args, f'{hint} && printf "%s|%s\\n" "$SPACE_MARKER" "$(command -v hermes || true)"'],
                    )
                    self.assertEqual(run.returncode, 0, f"{shell_bin} failed for `{hint}`: {run.stderr}")
                    self.assertRegex(run.stdout.strip(), r"^ok\|.*/\.local/bin/hermes$")

                if ZSH:
                    interactive = self._run_shell_cmd(
                        ZSH,
                        ["-dic", 'printf "%s|%s\\n" "$SPACE_MARKER" "$(command -v hermes || true)"'],
                        extra_env={"ZDOTDIR": zdot_env},
                    )
                    self.assertEqual(interactive.returncode, 0, interactive.stdout + interactive.stderr)
                    self.assertRegex(interactive.stdout.strip(), r"^ok\|.*/\.local/bin/hermes$")

                # Rerun stays idempotent.
                before = custom_zshrc.read_bytes()
                second = self._run_driver("/bin/zsh", extra_env={"ZDOTDIR": zdot_env})
                self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
                self.assertEqual(custom_zshrc.read_bytes(), before)

    def test_zsh_relative_or_empty_zdotdir_falls_back_to_home(self):
        for label, value in (("empty", ""), ("relative", "relative-zsh")):
            with self.subTest(case=label):
                self.setUp()
                result = self._run_driver("/bin/zsh", extra_env={"ZDOTDIR": value})
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self._assert_path_line(self.home / ".zshrc")
                self.assertIn("source ~/.zshrc", result.stdout)
                self.assertFalse((self.home / "relative-zsh").exists())

    def test_zsh_unwritable_or_non_regular_zdotdir_warns_without_aborting(self):
        # Hostile ZDOTDIR under a regular file blocker.
        blocker = self.home / "blocker"
        blocker.write_text("not a dir\n", encoding="utf-8")
        hostile_zdot = f"{_posix_path(self.home)}/blocker/zdot"
        result = self._run_driver("/bin/zsh", extra_env={"ZDOTDIR": hostile_zdot})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"Could not create {hostile_zdot}/.zshrc", result.stdout)
        self.assertFalse((self.home / ".zshrc").exists())

        # Non-regular .zshrc (directory) inside a custom ZDOTDIR with regular .zprofile.
        self.setUp()
        zdot_dir = self.home / ".config" / "zsh"
        (zdot_dir / ".zshrc").mkdir(parents=True)
        zprofile = zdot_dir / ".zprofile"
        zprofile.write_text("# custom zprofile\n", encoding="utf-8")
        zdot_env = _posix_path(zdot_dir)
        result = self._run_driver("/bin/zsh", extra_env={"ZDOTDIR": zdot_env})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("not a regular file", result.stdout)
        self._assert_path_line(zprofile)
        self.assertIn("source ~/.config/zsh/.zprofile", result.stdout)
        self.assertNotIn("source ~/.config/zsh/.zshrc", result.stdout)
        self.assertFalse((self.home / ".zshrc").exists())


if __name__ == "__main__":
    unittest.main()
