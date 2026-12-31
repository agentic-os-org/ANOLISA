# SPDX-License-Identifier: Apache-2.0
"""Regression tests for shell rc ~/.local/bin detection in install-hermes setup_path()."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"
BASH = shutil.which("bash") or "/bin/bash"
REQUIRED_UTILS = ("dirname", "mkdir", "ln", "tr", "grep", "basename", "touch", "awk")


@unittest.skipUnless(
    os.name == "posix" and Path(BASH).exists(),
    "POSIX bash environment is required",
)
class HermesRcPathMatchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        source = SCRIPT.read_text(encoding="utf-8")
        helper_start = source.index("is_termux() {")
        helper_end = source.index(
            "\n# ============================================================================\n# System detection"
        )
        cls.helpers = source[helper_start:helper_end]
        setup_start = source.index("setup_path() {")
        cls.setup_function = source[setup_start : source.index("\n}", setup_start) + 2]

    def _build_minimal_tool_bin(self, root: Path) -> Path:
        tool_bin = root / "tools"
        tool_bin.mkdir(exist_ok=True)
        for util in REQUIRED_UTILS:
            target = tool_bin / util
            if not target.exists():
                resolved = shutil.which(util)
                self.assertIsNotNone(resolved, f"missing host utility: {util}")
                os.symlink(resolved, target)
        return tool_bin

    def _run_setup_path(
        self,
        home: Path,
        *,
        shell: str = "/bin/bash",
        tool_bin: Path | None = None,
        env_extra: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        hermes_bin = home / "app" / "venv" / "bin" / "hermes"
        if not hermes_bin.exists():
            hermes_bin.parent.mkdir(parents=True, exist_ok=True)
            hermes_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            hermes_bin.chmod(0o755)
        if tool_bin is None:
            tool_bin = self._build_minimal_tool_bin(home)

        driver = (
            "set -e\n"
            'log_info() { echo "INFO: $*"; }\n'
            'log_warn() { echo "WARN: $*"; }\n'
            'log_success() { echo "SUCCESS: $*"; }\n'
            + self.helpers
            + "\n"
            + self.setup_function
            + "\nsetup_path\n"
        )
        env = {
            "HOME": str(home),
            "SHELL": shell,
            "PATH": str(tool_bin),
            "INSTALL_DIR": str(home / "app"),
            "USE_VENV": "true",
            "DISTRO": "ubuntu",
            "LC_ALL": "C",
        }
        if env_extra:
            env.update(env_extra)
        result = subprocess.run(
            [BASH, "-c", driver],
            cwd=home,
            env=env,
            text=True,
            capture_output=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def test_posix_rc_lookalike_and_commented_entries_still_append_local_bin(self) -> None:
        cases = (
            ("prefix_before_dot_local", 'export PATH="$HOME/app.local/bin:$PATH"\n'),
            ("suffix_hyphen", 'export PATH="$HOME/.local/bin-custom:$PATH"\n'),
            (
                "suffix_hyphen_var_expansion",
                'export PATH="$HOME/.local/bin-custom${PATH:+:$PATH}"\n',
            ),
            ("escaped_space_lookalike", "export PATH=$HOME/.local/bin\\ custom:$PATH\n"),
            ("suffix_digit", 'export PATH="$HOME/.local/bin2:$PATH"\n'),
            ("subdirectory", 'export PATH="$HOME/.local/bin/shims:$PATH"\n'),
            ("inline_comment", 'export PATH="/usr/bin:$PATH" # does not include ~/.local/bin\n'),
            ("other_var_name", 'export MY_PATH="$HOME/.local/bin:$MY_PATH"\n'),
            ("separate_command", 'export PATH="/usr/bin:$PATH"; echo "$HOME/.local/bin"\n'),
            ("different_prefix", 'export PATH="/opt/foo/.local/bin:$PATH"\n'),
            ("home_subdir", 'export PATH="$HOME/tools/.local/bin:$PATH"\n'),
            ("nested_home_prefix", 'export PATH="/opt/home/alice/.local/bin:$PATH"\n'),
            ("home_subdir_literal", 'export PATH="/home/alice/tools/.local/bin:$PATH"\n'),
            ("literal_home_dot_wildcard", 'export PATH="/home/alice/Xlocal/bin:$PATH"\n'),
            ("literal_users_dot_wildcard", 'export PATH="/Users/alice/Xlocal/bin:$PATH"\n'),
            ("literal_root_dot_wildcard", 'export PATH="/root/Xlocal/bin:$PATH"\n'),
        )
        for label, content in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as directory:
                home = Path(directory).resolve()
                bashrc = home / ".bashrc"
                bashrc.write_text(content, encoding="utf-8")
                self._run_setup_path(home, shell="/bin/bash")
                updated = bashrc.read_text(encoding="utf-8")
                self.assertTrue(updated.startswith(content))
                appended = updated[len(content) :]
                self.assertIn('export PATH="$HOME/.local/bin:$PATH"', appended)
                # Second run must be idempotent once the real entry exists.
                self._run_setup_path(home, shell="/bin/bash")
                self.assertEqual(bashrc.read_text(encoding="utf-8"), updated)

    def test_inactive_quoted_and_command_substitution_entries_still_append_local_bin(self) -> None:
        cases = (
            ("function_body", 'foo() {\n  export PATH="$HOME/.local/bin:$PATH"\n}\n'),
            ("heredoc", "cat <<'EOF'\nexport PATH=\"$HOME/.local/bin:$PATH\"\nEOF\n"),
            ("subshell", '( export PATH="$HOME/.local/bin:$PATH" )\n'),
            ("alias", "alias h='export PATH=\"$HOME/.local/bin:$PATH\"'\n"),
            ("command_substitution", 'x=$(export PATH="$HOME/.local/bin:$PATH")\n'),
        )
        for label, content in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as directory:
                home = Path(directory).resolve()
                bashrc = home / ".bashrc"
                bashrc.write_text(content, encoding="utf-8")
                self._run_setup_path(home, shell="/bin/bash")
                updated = bashrc.read_text(encoding="utf-8")
                self.assertTrue(updated.startswith(content))
                appended = updated[len(content):]
                self.assertIn('export PATH="$HOME/.local/bin:$PATH"', appended)
                self._run_setup_path(home, shell="/bin/bash")
                self.assertEqual(bashrc.read_text(encoding="utf-8"), updated)

    def test_posix_rc_real_local_bin_entries_are_not_duplicated(self) -> None:
        cases = (
            ("standard_export", 'export PATH="$HOME/.local/bin:$PATH"\n'),
            ("appended_export", 'export PATH="$PATH:$HOME/.local/bin"\n'),
            ("braced_home_trailing_slash", 'export PATH="${HOME}/.local/bin/:$PATH"\n'),
            ("tilde_unquoted", "export PATH=~/.local/bin:$PATH\n"),
            ("plain_assignment", 'PATH="$HOME/.local/bin:$PATH"\n'),
            ("quoted_var_expansion", 'export PATH="$HOME/.local/bin${PATH:+:$PATH}"\n'),
            ("unquoted_var_expansion", "PATH=$HOME/.local/bin${PATH:+:$PATH}\n"),
            ("line_continuation", "export PATH=$HOME/.local/bin\\\n:$PATH\n"),
            ("literal_home_single_quoted", "export PATH='/home/alice/.local/bin:/usr/bin'\n"),
            ("literal_macos_home", "export PATH='/Users/alice/.local/bin:/usr/bin'\n"),
            ("literal_root_home", "export PATH='/root/.local/bin:/usr/bin'\n"),
            ("with_inline_comment", 'export PATH="$HOME/.local/bin:$PATH" # hermes\n'),
            ("second_statement", 'export PATH="/usr/bin:$PATH"; export PATH="$HOME/.local/bin:$PATH"\n'),
            (
                "hermes_case_guard",
                'case ":$PATH:" in\n'
                '    *":$HOME/.local/bin:"*) ;;\n'
                '    *) export PATH="$HOME/.local/bin:$PATH" ;;\n'
                "esac\n",
            ),
        )
        for label, content in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as directory:
                home = Path(directory).resolve()
                bashrc = home / ".bashrc"
                bashrc.write_text(content, encoding="utf-8")
                self._run_setup_path(home, shell="/bin/bash")
                self.assertEqual(bashrc.read_text(encoding="utf-8"), content)

    def test_fish_rc_lookalike_and_commented_entries_still_append_local_bin(self) -> None:
        cases = (
            ("prefix_before_dot_local", 'fish_add_path "$HOME/app.local/bin"\n'),
            ("suffix_hyphen", 'fish_add_path "$HOME/.local/bin-custom"\n'),
            ("unquoted_suffix_hyphen", "fish_add_path $HOME/.local/bin-custom\n"),
            ("subdirectory", 'fish_add_path "$HOME/.local/bin/shims"\n'),
            ("full_line_comment", '# fish_add_path "$HOME/.local/bin"\n'),
            ("indented_comment", "  # fish_add_path ~/.local/bin\n"),
            ("inline_comment", "fish_add_path /opt/bin # not ~/.local/bin\n"),
            ("separate_command", 'fish_add_path /opt/bin; echo "$HOME/.local/bin"\n'),
            ("other_command_name", 'my_fish_add_path "$HOME/.local/bin"\n'),
            ("different_prefix", "fish_add_path /opt/foo/.local/bin\n"),
            ("home_subdir", "fish_add_path $HOME/tools/.local/bin\n"),
            ("quoted_home_subdir", 'fish_add_path "$HOME/tools/.local/bin"\n'),
            ("nested_home_prefix", 'fish_add_path "/opt/home/alice/.local/bin"\n'),
        )
        for label, content in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as directory:
                home = Path(directory).resolve()
                fish_cfg = home / ".config" / "fish" / "config.fish"
                fish_cfg.parent.mkdir(parents=True)
                fish_cfg.write_text(content, encoding="utf-8")
                self._run_setup_path(home, shell="/usr/bin/fish")
                updated = fish_cfg.read_text(encoding="utf-8")
                self.assertTrue(updated.startswith(content))
                appended = updated[len(content) :]
                self.assertIn('fish_add_path "$HOME/.local/bin"', appended)
                # Second run must not duplicate the entry.
                self._run_setup_path(home, shell="/usr/bin/fish")
                self.assertEqual(fish_cfg.read_text(encoding="utf-8"), updated)

    def test_fish_rc_real_local_bin_entries_are_not_duplicated(self) -> None:
        cases = (
            ("standard_quoted", 'fish_add_path "$HOME/.local/bin"\n'),
            ("tilde_unquoted", "fish_add_path ~/.local/bin\n"),
            ("with_flag_and_slash", 'fish_add_path --prepend "$HOME/.local/bin/"\n'),
            ("indented_with_comment", "  fish_add_path /home/alice/.local/bin # hermes\n"),
            ("literal_macos_home", "fish_add_path /Users/alice/.local/bin\n"),
            ("literal_root_home", "fish_add_path /root/.local/bin\n"),
            ("unquoted_var_suffix", "fish_add_path $HOME/.local/bin$suffix\n"),
            ("line_continuation", "fish_add_path $HOME/.local/bin\\\n  /opt/bin\n"),
        )
        for label, content in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as directory:
                home = Path(directory).resolve()
                fish_cfg = home / ".config" / "fish" / "config.fish"
                fish_cfg.parent.mkdir(parents=True)
                fish_cfg.write_text(content, encoding="utf-8")
                self._run_setup_path(home, shell="/usr/bin/fish")
                self.assertEqual(fish_cfg.read_text(encoding="utf-8"), content)

    def test_fish_rc_honors_absolute_xdg_config_home(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory).resolve()
            xdg_config_home = home / "settings"
            fish_cfg = xdg_config_home / "fish" / "config.fish"
            fish_cfg.parent.mkdir(parents=True)
            fish_cfg.write_text("set -gx CHECK_RC loaded\n", encoding="utf-8")

            result = self._run_setup_path(
                home,
                shell="/usr/bin/fish",
                env_extra={"XDG_CONFIG_HOME": str(xdg_config_home)},
            )

            updated = fish_cfg.read_text(encoding="utf-8")
            self.assertIn('fish_add_path "$HOME/.local/bin"', updated)
            self.assertIn(str(fish_cfg), result.stdout)
            self.assertFalse((home / ".config" / "fish" / "config.fish").exists())

            # A trailing slash still targets the same config and stays idempotent.
            self._run_setup_path(
                home,
                shell="/usr/bin/fish",
                env_extra={"XDG_CONFIG_HOME": str(xdg_config_home) + "/"},
            )
            self.assertEqual(fish_cfg.read_text(encoding="utf-8"), updated)

    def test_fish_rc_ignores_relative_xdg_config_home(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory).resolve()
            default_cfg = home / ".config" / "fish" / "config.fish"
            self._run_setup_path(
                home,
                shell="/usr/bin/fish",
                env_extra={"XDG_CONFIG_HOME": "relative-settings"},
            )

            self.assertIn(
                'fish_add_path "$HOME/.local/bin"',
                default_cfg.read_text(encoding="utf-8"),
            )
            self.assertFalse((home / "relative-settings").exists())

    def test_zsh_rc_with_lookalike_entry_still_appends_local_bin(self) -> None:
        content = 'export PATH="$HOME/.local/bin/shims:$PATH"\n'
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory).resolve()
            zshrc = home / ".zshrc"
            zshrc.write_text(content, encoding="utf-8")
            self._run_setup_path(home, shell="/bin/zsh")
            updated = zshrc.read_text(encoding="utf-8")
            self.assertTrue(updated.startswith(content))
            self.assertIn('export PATH="$HOME/.local/bin:$PATH"', updated[len(content) :])
            self._run_setup_path(home, shell="/bin/zsh")
            self.assertEqual(zshrc.read_text(encoding="utf-8"), updated)


if __name__ == "__main__":
    unittest.main()
