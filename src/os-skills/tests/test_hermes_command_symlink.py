# SPDX-License-Identifier: Apache-2.0
"""Regression test: hermes shim link must not dereference a directory symlink."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "POSIX bash required")
class HermesCommandSymlinkTest(unittest.TestCase):
    def test_replaces_symlink_to_directory_instead_of_linking_inside_it(self) -> None:
        source = SCRIPT.read_text(encoding="utf-8")
        marker = '    ln -sfn "$HERMES_BIN" "$command_link_dir/hermes"'
        self.assertIn(marker, source)
        snippet_start = source.index("    # Create a user-facing shim for the hermes command.")
        snippet_end = source.index('    if [ "$DISTRO" = "termux" ]; then', snippet_start)
        snippet = source[snippet_start:snippet_end]

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hermes_bin = root / "install" / "venv" / "bin" / "hermes"
            hermes_bin.parent.mkdir(parents=True)
            hermes_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            hermes_bin.chmod(0o755)

            target_dir = root / "decoy_dir"
            target_dir.mkdir()
            link_dir = root / "local_bin"
            link_dir.mkdir()
            shim = link_dir / "hermes"
            shim.symlink_to(target_dir)

            harness = (
                "set -euo pipefail\n"
                "log_info() { :; }\n"
                "log_success() { :; }\n"
                f'HERMES_BIN="{hermes_bin}"\n'
                f'command_link_dir="{link_dir}"\n'
                'command_link_display_dir="~/.local/bin"\n'
                + snippet
            )
            proc = subprocess.run(
                ["bash", "-c", harness], capture_output=True, text=True, timeout=10
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertTrue(shim.is_symlink())
            self.assertEqual(shim.resolve(), hermes_bin.resolve())
            self.assertFalse((target_dir / "hermes").exists())


if __name__ == "__main__":
    unittest.main()
