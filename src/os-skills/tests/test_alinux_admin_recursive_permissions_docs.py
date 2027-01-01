# SPDX-License-Identifier: Apache-2.0
"""Run the documented recursive permission commands on a scratch tree."""

import re
import shlex
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

GUIDE = (
    Path(__file__).resolve().parents[1]
    / "system-admin/alinux-admin/references/filesystem-management.md"
)


def command(pattern):
    (line,) = re.findall(rf"(?m)^{pattern} .*directory$", GUIDE.read_text(encoding="utf-8"))
    return shlex.split(line)


class RecursivePermissionDocsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "directory"
        (self.root / "sub").mkdir(parents=True)
        (self.root / "sub/data").write_text("data\n")
        (self.root / "tool").write_text("#!/bin/sh\n")
        (self.root / "sub/data").chmod(0o600)
        (self.root / "tool").chmod(0o700)
        (self.root / "sub").chmod(0o700)

    def run_command(self, argv):
        subprocess.run([*argv[:-1], str(self.root)], check=True, timeout=10)

    def user_entries(self, path):
        text = subprocess.run(
            ["getfacl", "-cpn", str(path)], check=True, capture_output=True, text=True, timeout=10
        ).stdout
        return re.findall(r"(?m)^((?:default:)?user:\d+:\S+)", text)

    def test_chmod_keeps_data_files_non_executable(self):
        self.run_command(command("chmod -R"))
        modes = {
            name: (self.root / name).stat().st_mode & 0o777
            for name in ("sub", "sub/data", "tool")
        }
        self.assertEqual(modes, {"sub": 0o755, "sub/data": 0o644, "tool": 0o755})

    def test_acl_examples_grant_directory_access(self):
        for pattern in ("setfacl -d -m", "setfacl -R -m"):
            with self.subTest(command=pattern):
                self.assertEqual(command(pattern)[3], "u:username:rwX")

    @unittest.skipUnless(shutil.which("setfacl") and shutil.which("getfacl"), "requires acl")
    def test_acl_user_can_enter_directories(self):
        for pattern in ("setfacl -d -m", "setfacl -R -m"):
            argv = [part.replace("username", "12345") for part in command(pattern)]
            self.run_command(argv)
        self.assertEqual(self.user_entries(self.root / "sub"), ["user:12345:rwx"])
        self.assertEqual(self.user_entries(self.root / "sub/data"), ["user:12345:rw-"])
        (self.root / "new").mkdir()
        self.assertEqual(
            self.user_entries(self.root / "new"), ["user:12345:rwx", "default:user:12345:rwx"]
        )


if __name__ == "__main__":
    unittest.main()
