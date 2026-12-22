#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Unit-level checks for ensure_path() in install-claude-code.sh."""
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
    / "install-claude-code"
    / "scripts"
    / "install-claude-code.sh"
)


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "bash required")
class EnsurePathTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bash = shutil.which("bash")
        source = SCRIPT.read_text(encoding="utf-8")
        match = re.search(r"^ensure_path\(\) \{.*?^\}", source, re.M | re.S)
        if match is None:
            raise unittest.SkipTest("ensure_path() not found in installer")
        cls.function = match.group(0)

    def invoke(self, home, target, path_prefix=""):
        driver = (
            "set -euo pipefail\n"
            'warn() { echo "WARN: $*"; }\n'
            'info() { echo "INFO: $*"; }\n'
            f"{self.function}\n"
            'ensure_path "$1"\n'
        )
        return subprocess.run(
            [self.bash, "-c", driver, "ensure_path", target],
            env={"HOME": str(home),
                 "PATH": path_prefix + os.pathsep + os.environ.get("PATH", "")},
            text=True, capture_output=True, timeout=15,
        )

    def make_home(self, bashrc_content=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        if bashrc_content is not None:
            (home / ".bashrc").write_text(bashrc_content, encoding="utf-8")
        return home

    def test_appends_newline_for_unterminated_file(self):
        home = self.make_home("alias ll='ls -l'")
        target = str(home / "bin")
        result = self.invoke(home, target)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            (home / ".bashrc").read_text(encoding="utf-8"),
            "alias ll='ls -l'\n" f'export PATH="{target}:$PATH"\n',
        )
        home = self.make_home("# rc\n")
        target = str(home / "bin")
        self.assertEqual(self.invoke(home, target).returncode, 0)
        expected = f'# rc\nexport PATH="{target}:$PATH"\n'
        self.assertEqual((home / ".bashrc").read_text(encoding="utf-8"), expected)

    def test_comment_mention_does_not_suppress_export(self):
        home = self.make_home()
        target = str(home / "bin")
        (home / ".bashrc").write_text(f"# {target} is the bin dir\n", encoding="utf-8")
        result = self.invoke(home, target)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        expected = f'# {target} is the bin dir\nexport PATH="{target}:$PATH"\n'
        self.assertEqual((home / ".bashrc").read_text(encoding="utf-8"), expected)

    def test_existing_path_before_many_other_exports_is_not_duplicated(self):
        home = self.make_home()
        target = str(home / "bin")
        rc = home / ".bashrc"
        self.assertEqual(self.invoke(home, target).returncode, 0)
        self.assertEqual(rc.read_text(encoding="utf-8"), f'export PATH="{target}:$PATH"\n')
        content = rc.read_text(encoding="utf-8") + 'export PATH="/other:$PATH"\n' * 10000
        rc.write_text(content, encoding="utf-8")
        result = self.invoke(home, target)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(rc.read_text(encoding="utf-8"), content)

    def test_bashrc_directory_warns_without_aborting(self):
        home = self.make_home()
        (home / ".bashrc").mkdir()
        result = self.invoke(home, str(home / "bin"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Could not update", result.stdout)
        self.assertTrue((home / ".bashrc").is_dir())

    def test_lookalike_unrelated_and_inline_comment_entries_do_not_suppress_export(self):
        cases = (
            ("prefix_directory", 'export PATH="/opt{t}:$PATH"\n'),
            ("suffix_hyphen", 'export PATH="{t}-custom:$PATH"\n'),
            ("suffix_hyphen_var_expansion", 'export PATH="{t}-custom${{PATH:+:$PATH}}"\n'),
            ("suffix_digit", 'export PATH="{t}2:$PATH"\n'),
            ("subdirectory", 'export PATH="{t}/shims:$PATH"\n'),
            ("escaped_space_lookalike", "export PATH={t}\\ custom:$PATH\n"),
            ("other_var_name", 'export MY_PATH="{t}:$MY_PATH"\n'),
            ("inline_comment", 'export PATH="/usr/bin:$PATH" # todo {t}\n'),
            ("inline_commented_export", 'export PATH="/usr/bin:$PATH" # export PATH="{t}:$PATH"\n'),
            ("separate_command", 'export PATH="/usr/bin:$PATH"; echo "{t}"\n'),
            ("other_assignment", 'export PATH="/usr/bin:$PATH" FOO="{t}"\n'),
            ("regex_dot_wildcard", 'export PATH="{dot_wild}:$PATH"\n'),
        )
        for label, template in cases:
            with self.subTest(case=label):
                home = self.make_home()
                target = str(home / ".local" / "bin")
                content = template.format(
                    t=target, dot_wild=str(home / "Xlocal" / "bin")
                )
                rc = home / ".bashrc"
                rc.write_text(content, encoding="utf-8")
                result = self.invoke(home, target)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                updated = rc.read_text(encoding="utf-8")
                self.assertEqual(updated, content + f'export PATH="{target}:$PATH"\n')
                rerun = self.invoke(home, target)
                self.assertEqual(rerun.returncode, 0, rerun.stdout + rerun.stderr)
                self.assertEqual(rc.read_text(encoding="utf-8"), updated)

    def test_valid_path_assignments_are_not_duplicated(self):
        cases = (
            ("prepended_export", 'export PATH="{t}:$PATH"\n'),
            ("appended_export", 'export PATH="$PATH:{t}"\n'),
            ("trailing_slash", 'export PATH="{t}/:$PATH"\n'),
            ("single_quoted", "export PATH='{t}:/usr/bin'\n"),
            ("plain_assignment", "PATH={t}:$PATH\n"),
            ("plus_equals", 'PATH+=":{t}"\n'),
            ("var_expansion_suffix", 'export PATH="{t}${{PATH:+:$PATH}}"\n'),
            ("line_continuation", "export PATH={t}\\\n:$PATH\n"),
            ("with_inline_comment", 'export PATH="{t}:$PATH" # claude\n'),
            ("second_statement", 'export PATH="/usr/bin:$PATH"; export PATH="{t}:$PATH"\n'),
            ("after_lookalike", 'export PATH="{t}-custom:{t}:$PATH"\n'),
        )
        for label, template in cases:
            with self.subTest(case=label):
                home = self.make_home()
                target = str(home / ".local" / "bin")
                content = template.format(t=target)
                rc = home / ".bashrc"
                rc.write_text(content, encoding="utf-8")
                result = self.invoke(home, target)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(rc.read_text(encoding="utf-8"), content)

    def test_regex_metacharacters_in_target_dir_are_matched_literally(self):
        home = self.make_home()
        target = str(home / "dir[1]+(a)" / ".local" / "bin")
        lookalike = str(home / "dir[1]+(a)" / "Xlocal" / "bin")
        rc = home / ".bashrc"
        initial = f'export PATH="{lookalike}:$PATH"\n'
        rc.write_text(initial, encoding="utf-8")
        result = self.invoke(home, target)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        expected = initial + f'export PATH="{target}:$PATH"\n'
        self.assertEqual(rc.read_text(encoding="utf-8"), expected)
        rerun = self.invoke(home, target)
        self.assertEqual(rerun.returncode, 0, rerun.stdout + rerun.stderr)
        self.assertEqual(rc.read_text(encoding="utf-8"), expected)


if __name__ == "__main__":
    unittest.main()
