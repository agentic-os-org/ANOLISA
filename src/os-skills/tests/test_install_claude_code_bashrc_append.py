#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for the ~/.bashrc PATH append in install-claude-code.sh.

ensure_path() used a bare `echo >>`: an unterminated ~/.bashrc got the export
glued onto its last command, comment mentions hid the PATH export, and a
read-only ~/.bashrc aborted the installer under `set -e`.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

INSTALLER = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "install-claude-code"
    / "scripts"
    / "install-claude-code.sh"
)


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "bash required")
class BashrcAppendTests(unittest.TestCase):
    def run_install(self, bashrc_template=None, bashrc_mode=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        home, tools = root / "home", root / "bin"
        home.mkdir()
        tools.mkdir()
        for cmd in ("bash", "cut", "sed", "dirname", "grep", "mkdir", "rm",
                    "chmod", "mv", "cat", "tr", "head", "env", "date"):
            found = shutil.which(cmd)
            if found:
                (tools / cmd).symlink_to(found)

        def stub(path, body):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("#!/bin/bash\n" + body + "\n", encoding="utf-8")
            path.chmod(0o755)

        stub(tools / "curl",
             'mkdir -p "$HOME/.local/bin"\n'
             'printf "#!/bin/bash\\nexit 0\\n" > "$HOME/.local/bin/claude"\n'
             'chmod +x "$HOME/.local/bin/claude"\n'
             "exit 0")
        for tool in ("git", "tar", "gzip", "rpm"):
            stub(tools / tool, "exit 0")
        for tool in ("node", "npm"):
            stub(tools / tool, "exit 1")

        bashrc = home / ".bashrc"
        if bashrc_template is not None:
            bashrc.write_text(bashrc_template.format(home=home), encoding="utf-8")
            if bashrc_mode is not None:
                bashrc.chmod(bashrc_mode)

        result = subprocess.run(
            [str(tools / "bash"), str(INSTALLER)], cwd=root,
            env={"HOME": str(home), "PATH": str(tools),
                 "ANOLISA_TOKENLESS_ADAPTER_DIR": str(root / "no-adapter")},
            text=True, capture_output=True, timeout=30)
        return result, home, bashrc

    def test_unterminated_bashrc_gets_newline_before_export(self):
        result, home, bashrc = self.run_install("alias ll='ls -l'")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            bashrc.read_text(encoding="utf-8"),
            "alias ll='ls -l'\n" f'export PATH="{home}/.local/bin:$PATH"\n',
        )

    def test_comment_mentioning_directory_does_not_suppress_export(self):
        result, home, bashrc = self.run_install(
            "# note: {home}/.local/bin was added by hand\n")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            bashrc.read_text(encoding="utf-8"),
            f"# note: {home}/.local/bin was added by hand\n"
            f'export PATH="{home}/.local/bin:$PATH"\n',
        )

    def test_lookalike_and_inline_comment_entries_do_not_suppress_export(self):
        cases = (
            ("lookalike_suffix", 'export PATH="{home}/.local/bin-custom:$PATH"\n'),
            ("other_var_name", 'export MY_PATH="{home}/.local/bin:$MY_PATH"\n'),
            ("inline_comment", 'export PATH="/usr/bin:$PATH" # {home}/.local/bin\n'),
        )
        for label, template in cases:
            with self.subTest(case=label):
                result, home, bashrc = self.run_install(template)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(
                    bashrc.read_text(encoding="utf-8"),
                    template.format(home=home)
                    + f'export PATH="{home}/.local/bin:$PATH"\n',
                )

    @unittest.skipIf(
        hasattr(os, "geteuid") and os.geteuid() == 0,
        "Permission-based case requires a non-root POSIX process",
    )
    def test_readonly_bashrc_warns_without_aborting(self):
        for content in ("alias x=1\n", "alias x=1"):
            with self.subTest(content=content):
                result, _, bashrc = self.run_install(content, bashrc_mode=0o444)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(bashrc.read_text(encoding="utf-8"), content)
                self.assertIn("Could not update", result.stdout + result.stderr)

    def test_home_relative_path_entries_are_not_duplicated(self):
        cases = (
            ("double_quoted", 'export PATH="$HOME/.local/bin:$PATH"\n'),
            ("braced", 'export PATH="${{HOME}}/.local/bin:$PATH"\n'),
            ("unquoted", "export PATH=$HOME/.local/bin:$PATH\n"),
            ("tilde", "export PATH=~/.local/bin:$PATH\n"),
        )
        for label, template in cases:
            with self.subTest(case=label):
                result, home, bashrc = self.run_install(template)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(
                    bashrc.read_text(encoding="utf-8"),
                    template.format(home=home),
                )

    def test_quoted_home_literal_still_gets_literal_export(self):
        template = "export PATH='$HOME/.local/bin:$PATH'\n"
        result, home, bashrc = self.run_install(template)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            bashrc.read_text(encoding="utf-8"),
            template + f'export PATH="{home}/.local/bin:$PATH"\n',
        )


if __name__ == "__main__":
    unittest.main()
