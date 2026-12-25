# SPDX-License-Identifier: Apache-2.0
"""Installer diagnostics must print caller text verbatim, including backslashes."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

OS_SKILLS = Path(__file__).resolve().parents[1]
CLAUDE = OS_SKILLS / "ai" / "install-claude-code" / "scripts" / "install-claude-code.sh"
HERMES = OS_SKILLS / "ai" / "install-hermes" / "scripts" / "install.sh"

ANSI_SEQUENCE = re.compile(r"\x1b\[[0-9;]*m")


def _plain(text: str) -> str:
    return ANSI_SEQUENCE.sub("", text)


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "bash required")
class InstallerMessageBackslashesTests(unittest.TestCase):
    def test_claude_rejected_arguments_are_printed_verbatim(self) -> None:
        bash = shutil.which("bash")
        assert bash is not None
        with tempfile.TemporaryDirectory(prefix="claude-message-") as directory:
            env = {"HOME": directory, "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LC_ALL": "C"}
            cases = (
                (r"--foo\cbar", "Unknown option: --foo\\cbar"),
                (r"C:\new\cfile", "Unexpected argument: C:\\new\\cfile"),
                (r"--foo\nbar", "Unknown option: --foo\\nbar"),
            )
            for arg, expected in cases:
                with self.subTest(arg=arg):
                    result = subprocess.run(
                        [bash, str(CLAUDE), arg],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=10,
                        check=False,
                    )
                    stderr = _plain(result.stderr)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn(expected, stderr)
                    self.assertIn(f"{expected}\nUsage:", stderr)

    def test_hermes_log_helpers_keep_backslashes_literal(self) -> None:
        bash = shutil.which("bash")
        assert bash is not None
        source = HERMES.read_text(encoding="utf-8")
        definitions = source[source.index("# Colors") : source.index("can_use_tty() {")]
        message = r"C:\new\cfile --foo\cbar\tail" + "\\"
        prefixes = (
            ("log_info", "→"),
            ("log_success", "✓"),
            ("log_warn", "⚠"),
            ("log_error", "✗"),
        )
        for function, prefix in prefixes:
            with self.subTest(function=function):
                harness = "set -eu\n" + definitions + f'\n{function} "$TEST_MESSAGE"\n'
                result = subprocess.run(
                    [bash, "-c", harness],
                    env={
                        "HOME": tempfile.gettempdir(),
                        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                        "LC_ALL": "C",
                        "TEST_MESSAGE": message,
                    },
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(_plain(result.stdout), f"{prefix} {message}\n")


if __name__ == "__main__":
    unittest.main()
