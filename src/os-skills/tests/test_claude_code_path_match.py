#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Check PATH persistence in a fresh Bash using only temporary startup files."""

import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "install-claude-code"
    / "scripts"
    / "install-claude-code.sh"
)
BASH = shutil.which("bash")
BASE_PATH = "/usr/bin:/bin"


@unittest.skipUnless(BASH, "bash required")
class PathMatchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        source = SCRIPT.read_text(encoding="utf-8")
        match = re.search(r"^ensure_path\(\) \{.*?^\}", source, re.M | re.S)
        if match is None:
            raise AssertionError("ensure_path() missing from installer")
        cls.driver = (
            "set -euo pipefail\n"
            'warn() { echo "$*" >&2; }\n'
            "info() { :; }\n"
            f"{match.group()}\n"
            'ensure_path "$1"\n'
            'printf %s "$PATH"'
        )

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.rc = self.home / ".bashrc"
        self.target = str(self.home / ".local/bin")

    def bash(self, code: str, *args: str) -> str:
        result = subprocess.run(
            [BASH, "--noprofile", "--norc", "-c", code, "test", *args],
            cwd=self.home,
            env={"HOME": str(self.home), "PATH": BASE_PATH, "LC_ALL": "C"},
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stderr, "")
        return result.stdout

    def target_count(self) -> int:
        # Load only the controlled fixture in a separate, non-interactive shell.
        path = self.bash('set -e; source "$HOME/.bashrc"; printf %s "$PATH"')
        return sum(entry.rstrip("/") == self.target for entry in path.split(":"))

    def assert_path(self, initial: str, *, present: bool) -> None:
        self.rc.write_text(initial, encoding="utf-8")
        self.assertEqual(self.target_count(), int(present))
        expected = initial
        if not present:
            if not initial.endswith("\n"):
                expected += "\n"
            expected += f'export PATH="{self.target}:$PATH"\n'

        # Each invocation starts without the installer's temporary PATH change.
        for _ in range(2):
            current = self.bash(self.driver, self.target)
            self.assertEqual(current, f"{self.target}:{BASE_PATH}")
            self.assertEqual(self.rc.read_text(encoding="utf-8"), expected)
        self.assertEqual(self.target_count(), 1)

    def test_quoted_whitespace_belongs_to_the_entry(self) -> None:
        for name in (self.target, "$HOME/.local/bin", "${HOME}/.local/bin"):
            for suffix in (" tools", "\told", " ", "/ tools"):
                with self.subTest(name=name, suffix=suffix):
                    row = f'export PATH="{name}{suffix}:$PATH"\n'
                    self.assert_path(row, present=False)

    def test_lookalikes_in_different_positions(self) -> None:
        for value in (
            f"/opt{self.target}:$PATH",
            "$HOME/.local/bin-old:$PATH",
            "$PATH:$HOME/.local/bin tools:/other",
            "$PATH:${HOME}/.local/bin tools",
            "::$HOME/.local/bin tools::",
            " $HOME/.local/bin:$PATH",
            "$HOME/.local/bin;old:$PATH",
            "$HOME/.local/bin#old:$PATH",
            "$HOME/.local/bin$USER:$PATH",
        ):
            with self.subTest(value=value):
                self.assert_path(f'USER=old\nexport PATH="{value}"\n', present=False)

    def test_exact_first_middle_last_and_empty_entries(self) -> None:
        for value in (
            f"{self.target}:$PATH",
            "$PATH:$HOME/.local/bin:/opt/bin",
            "$PATH:${HOME}/.local/bin/",
            "::$HOME/.local/bin::",
            "/tools#1:$HOME/.local/bin:$PATH",
            "$HOME/.local/bin tools:$HOME/.local/bin:$PATH",
            "$HOME/.local/bin${PATH:+:$PATH}",
            "/other${PATH:+:$PATH}:$HOME/.local/bin",
            "${PATH:+$PATH:}$HOME/.local/bin",
        ):
            with self.subTest(value=value):
                self.assert_path(f'export PATH="{value}"\n', present=True)

    def test_literal_spaces_and_pattern_characters_in_target(self) -> None:
        self.target = str(self.home / "my tools[1]+(dev)/bin")
        for name in (self.target, "$HOME/my tools[1]+(dev)/bin"):
            with self.subTest(name=name):
                self.assert_path(f'PATH="{name}/:$PATH"\n', present=True)
                self.assert_path(f'PATH="{name} old:$PATH"\n', present=False)

    def test_quotes_and_shell_word_boundaries(self) -> None:
        for row in (
            f"export PATH='{self.target} tools:/usr/bin'",
            "export PATH='$HOME/.local/bin:/usr/bin'",
            r'export PATH="\$HOME/.local/bin:$PATH"',
            r"export PATH=\$HOME/.local/bin:$PATH",
            'export PATH="~/.local/bin:$PATH"',
            'export PATH="$HOME/.local/bin"-old:$PATH',
            'PATH+="$HOME/.local/bin:$PATH"',
            'export PATH="/tools PATH=$HOME/.local/bin extra:$PATH"',
            'export PATH="/tools; PATH=$HOME/.local/bin extra:$PATH"',
            'export PATH=/bin; echo PATH="$HOME/.local/bin" >/dev/null',
            'export PATH=/usr/bin # PATH="$HOME/.local/bin"',
            'export OTHER_PATH="$HOME/.local/bin:$PATH"',
        ):
            with self.subTest(row=row):
                self.assert_path(row + "\n", present=False)

    def test_command_boundaries_and_multiple_assignments(self) -> None:
        for row in (
            'if true; then export PATH="$HOME/.local/bin:$PATH"; fi',
            'export X=1 PATH="$HOME/.local/bin:$PATH"',
            'declare -x PATH="$HOME/.local/bin:$PATH"',
        ):
            with self.subTest(row=row):
                self.assert_path(row + "\n", present=True)
        for row in (
            'export OTHER="x; PATH=$HOME/.local/bin:$PATH"',
            'export OTHER="PATH=$HOME/.local/bin:$PATH"',
            'export PATH="$HOME/.local/bin:$PATH" PATH=/usr/bin',
            ': PATH="$HOME/.local/bin:$PATH"',
        ):
            with self.subTest(row=row):
                self.assert_path(row + "\n", present=False)

    def test_existing_shell_spellings(self) -> None:
        for row in (
            f"export PATH='{self.target}:/usr/bin'",
            'PATH+=":$HOME/.local/bin"',
            "export PATH=~/.local/bin:$PATH",
            "export PATH=$HOME/.local/bin OTHER=ok",
            'export PATH="$PATH":$HOME/.local/bin # comment',
            "export PATH=$HOME/.local/bin\\\n:$PATH",
        ):
            with self.subTest(row=row):
                self.assert_path(row + "\n", present=True)

    def test_unterminated_lookalike_gets_a_separate_export(self) -> None:
        self.assert_path('export PATH="$HOME/.local/bin tools:$PATH"', present=False)

    def test_installer_does_not_execute_startup_commands(self) -> None:
        initial = 'exit 42\nexport PATH="$HOME/.local/bin tools:$PATH"\n'
        self.rc.write_text(initial, encoding="utf-8")
        self.bash(self.driver, self.target)
        self.assertEqual(
            self.rc.read_text(encoding="utf-8"),
            initial + f'export PATH="{self.target}:$PATH"\n',
        )


if __name__ == "__main__":
    unittest.main()
