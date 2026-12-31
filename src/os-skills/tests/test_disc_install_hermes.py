# SPDX-License-Identifier: Apache-2.0
"""Exercise the Hermes command installed from a relative PATH entry."""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"
BASH = shutil.which("bash")


@unittest.skipUnless(BASH, "requires Bash")
class HermesRelativePathTest(unittest.TestCase):
    def test_no_venv_link_works_outside_checkout(self) -> None:
        source = SCRIPT.read_text(encoding="utf-8")
        # Run the real argument parser and setup_path without installing dependencies.
        harness = source[: source.index("\nmain() {")] + """
cd "$INSTALL_DIR"
setup_path
cd "$HOME"
PATH="$HOME/.local/bin"
hermes
"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "checkout").mkdir()
            stub = root / "tool bin" / "hermes"
            stub.parent.mkdir()
            stub.write_text("#!/bin/sh\necho hermes-stub\n", encoding="utf-8")
            stub.chmod(0o755)

            result = subprocess.run(
                [BASH, "-s", "--", "--no-venv", "--dir", "checkout"],
                cwd=tmp,
                env={
                    "HOME": tmp,
                    "SHELL": "/bin/bash",
                    "PATH": "../tool bin:/usr/bin:/bin",
                },
                input=harness,
                universal_newlines=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.splitlines()[-1], "hermes-stub")
            self.assertTrue((root / ".local/bin/hermes").samefile(stub))


if __name__ == "__main__":
    unittest.main()
