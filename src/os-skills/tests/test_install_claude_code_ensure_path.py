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


if __name__ == "__main__":
    unittest.main()
