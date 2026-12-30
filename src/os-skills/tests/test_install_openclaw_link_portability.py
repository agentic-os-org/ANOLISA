# SPDX-License-Identifier: Apache-2.0
"""The wrapper must reach its sibling installer without GNU readlink."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

WRAPPER = (
    Path(__file__).resolve().parents[1]
    / "ai/install-openclaw/scripts/install-openclaw.sh"
)


@unittest.skipUnless(os.name == "posix", "requires a POSIX shell and symlinks")
class PortableWrapperTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.entry = self.bin / "install-openclaw"
        self.script = self.root / "real dir" / "wrapper"
        self.script.parent.mkdir()
        shutil.copyfile(WRAPPER, self.script)
        self.script.chmod(0o755)
        self.stub("python3", 'printf "%s\\\\0" "$PWD" "$@"')
        self.stub(
            "readlink",
            '[ "$#" = 1 ] || exit 64\n' 'exec "$SYSTEM_READLINK" "$1"',
        )

    def stub(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
        path.chmod(0o755)

    def launch(self, command="install-openclaw"):
        return subprocess.run(
            [command, "--help", "two words"],
            cwd=self.root,
            env={
                **os.environ,
                "PATH": f"{self.bin}:{os.environ['PATH']}",
                "SYSTEM_READLINK": shutil.which("readlink"),
                "CDPATH": str(self.bin),
            },
            capture_output=True,
            timeout=5,
        )

    def check_launch(self, command="install-openclaw"):
        result = self.launch(command)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout.split(b"\0"),
            [
                os.fsencode(self.root),
                os.fsencode(self.script.with_name("install_openclaw.py")),
                b"--help",
                b"two words",
                b"",
            ],
        )

    def test_direct_launch_needs_no_readlink(self):
        self.stub("readlink", "exit 1")
        self.check_launch(str(self.script))

    def test_relative_chain_uses_physical_parent(self):
        (self.script.parent / "nested").mkdir()
        (self.root / "alias").symlink_to("real dir/nested")
        (self.root / "hop").symlink_to("alias/../wrapper")
        self.entry.symlink_to("../hop")
        self.check_launch()

    def test_absolute_target_keeps_trailing_newlines(self):
        directory = self.root / "installer\n"
        directory.mkdir()
        self.script = self.script.rename(directory / "wrapper\n")
        self.entry.symlink_to(self.script)
        self.check_launch()

    def test_unresolvable_target_never_launches_python(self):
        self.entry.symlink_to(self.script)
        for target in ("install-openclaw", ".", "missing"):
            with self.subTest(target=target):
                self.stub("readlink", f"echo '{target}'")
                result = self.launch()
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, b"")


if __name__ == "__main__":
    unittest.main()
