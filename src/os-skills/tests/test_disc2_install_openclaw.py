# SPDX-License-Identifier: Apache-2.0
"""Check how the OpenClaw wrapper locates its Python installer."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

WRAPPER = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "install-openclaw"
    / "scripts"
    / "install-openclaw.sh"
)


@unittest.skipUnless(os.name == "posix", "requires a POSIX shell and symlinks")
class OpenClawWrapperPathTest(unittest.TestCase):
    def test_path_symlink_uses_installer_beside_real_wrapper(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bindir = root / "bin"
            bindir.mkdir()
            (root / "skill entry").symlink_to(WRAPPER)
            (bindir / "install-openclaw").symlink_to("../skill entry")
            stub = bindir / "python3"
            stub.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n', encoding="utf-8")
            stub.chmod(0o755)

            result = subprocess.run(
                ["install-openclaw", "--provider", "coding", "--help"],
                cwd=tmp,
                env={"PATH": str(bindir) + os.pathsep + os.defpath},
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                universal_newlines=True,
                timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            path, *args = result.stdout.splitlines()
            installer = Path(path)
            self.assertTrue(installer.is_file(), path)
            self.assertEqual(
                installer.resolve(), WRAPPER.with_name("install_openclaw.py")
            )
            self.assertEqual(args, ["--billing", "coding", "--help"])
