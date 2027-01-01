#!/usr/bin/env python3
# Copyright 2026 Alibaba Cloud Linux Team
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Regression tests for safe /etc/os-release parsing in install-claude-code.sh."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

INSTALLER = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "install-claude-code"
    / "scripts"
    / "install-claude-code.sh"
)


def _extract_functions_before_main(script_text: str) -> str:
    """Return script up to (excluding) the final `main "$@"` invocation."""
    lines = script_text.splitlines()
    for idx in range(len(lines) - 1, -1, -1):
        if lines[idx].strip().startswith("main "):
            return "\n".join(lines[:idx]) + "\n"
    raise AssertionError("Could not locate `main` invocation in install-claude-code.sh")


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "POSIX bash required")
class ClaudeCodeOsReleaseParsingTests(unittest.TestCase):
    def _run_check_alinux(
        self,
        os_release_text: str | None,
        *,
        mode: int | None = None,
    ) -> tuple[subprocess.CompletedProcess[str], Path]:
        tmp = tempfile.TemporaryDirectory(prefix="claude-osrel-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        bindir = root / "bin"
        bindir.mkdir()
        for tool in ("bash", "cut", "sed", "touch"):
            real = shutil.which(tool)
            if real:
                (bindir / tool).symlink_to(real)

        os_rel = root / "os-release"
        if os_release_text is not None:
            os_rel.write_bytes(os_release_text.encode("utf-8"))
            if mode is not None:
                os_rel.chmod(mode)
                self.addCleanup(lambda p=os_rel: p.chmod(0o600) if p.exists() else None)

        script_text = _extract_functions_before_main(
            INSTALLER.read_text(encoding="utf-8")
        ).replace("/etc/os-release", str(os_rel))

        harness = root / "harness.sh"
        harness.write_text(script_text + "\ncheck_alinux\n", encoding="utf-8")
        harness.chmod(0o755)

        proc = subprocess.run(
            [str(bindir / "bash"), str(harness)],
            env={"HOME": str(root), "PATH": str(bindir), "LC_ALL": "C"},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
        )
        return proc, root

    def test_command_substitution_in_os_release_is_not_executed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="claude-osrel-marker-") as mtmp:
            m1 = Path(mtmp) / "pwned_id"
            m2 = Path(mtmp) / "pwned_pretty"
            proc, _ = self._run_check_alinux(
                f'ID="$(touch {m1}; echo alinux)"\n'
                f'VERSION_ID="4.0"\n'
                f'PRETTY_NAME="Alinux $(touch {m2})"\n'
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertFalse(m1.exists(), "command substitution in ID was executed")
            self.assertFalse(m2.exists(), "command substitution in PRETTY_NAME was executed")

    def test_backticks_and_raw_commands_in_os_release_are_not_executed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="claude-osrel-bt-") as mtmp:
            m1 = Path(mtmp) / "pwned_line"
            m2 = Path(mtmp) / "pwned_bt"
            proc, _ = self._run_check_alinux(
                f"touch {m1}\n"
                f"NAME=`touch {m2}`\n"
                "ID=alinux\n"
                "VERSION_ID=4.1\n"
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertFalse(m1.exists(), "raw command line in os-release was executed")
            self.assertFalse(m2.exists(), "backtick command in os-release was executed")
            self.assertIn("Alinux 4 detected.", proc.stdout)

    def test_unquoted_shell_metacharacters_in_unrelated_field_do_not_abort(self) -> None:
        proc, _ = self._run_check_alinux(
            "ID=alinux\n"
            "VERSION_ID=4.2\n"
            "PRETTY_NAME=Alibaba Cloud Linux (4.2)\n"
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("Alinux 4 detected.", proc.stdout)

    def test_unset_variable_reference_in_os_release_does_not_abort(self) -> None:
        proc, _ = self._run_check_alinux(
            'ID="alinux"\n'
            'VERSION_ID="4"\n'
            'HOME_URL="https://example.invalid/$UNSET_OS_RELEASE_VAR"\n'
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("Alinux 4 detected.", proc.stdout)

    @unittest.skipIf(
        hasattr(os, "geteuid") and os.geteuid() == 0,
        "Unreadable 0o000 file check requires non-root",
    )
    def test_unreadable_os_release_warns_without_aborting(self) -> None:
        proc, _ = self._run_check_alinux('ID="alinux"\nVERSION_ID="4"\n', mode=0o000)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("cannot verify OS", proc.stdout)

    def test_quotes_crlf_comments_and_last_wins_parsing(self) -> None:
        proc, _ = self._run_check_alinux(
            "# comment line\r\n"
            "ID='ubuntu'\r\n"
            'ID="alinux"\r\n'
            "VERSION_ID='3.2'\r\n"
            "VERSION_ID=4.0\r\n"
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("Alinux 4 detected.", proc.stdout)

    def test_compatible_rhel_family_single_quoted(self) -> None:
        proc, _ = self._run_check_alinux(
            "ID='anolis'\n"
            "VERSION_ID='23.1'\n"
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("compatible RHEL-family OS: anolis 23", proc.stdout)

    def test_whitespace_around_os_release_values_is_trimmed(self) -> None:
        cases = (
            ('ID= "alinux"\nVERSION_ID= "4.0"\n', "Alinux 4 detected."),
            ("ID= alinux\nVERSION_ID= 4.0\n", "Alinux 4 detected."),
            ('ID="alinux" \nVERSION_ID="4.0" \n', "Alinux 4 detected."),
            (
                "ID= 'anolis'\nVERSION_ID= '23.1'\n",
                "compatible RHEL-family OS: anolis 23",
            ),
        )
        for text, expected in cases:
            with self.subTest(os_release=text):
                proc, _ = self._run_check_alinux(text)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn(expected, proc.stdout)
                self.assertNotIn("Unrecognized OS", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
