# SPDX-License-Identifier: Apache-2.0
"""install_node must keep the managed Node.js when ~/.local/bin cannot be used.

The convenience links for node/npm/npx ran mkdir -p "$HOME/.local/bin"
unguarded under set -e. A regular file or dangling symlink at ~/.local/bin
aborted the installer after the runtime was already extracted, without
exporting the managed bin directory or reporting HAS_NODE.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "install-hermes"
    / "scripts"
    / "install.sh"
)
SOURCE = SCRIPT.read_text(encoding="utf-8")
START = SOURCE.index("install_node() {")
FUNCTION = SOURCE[START : SOURCE.index("\n}", START) + 2]
DRIVER = (
    "set -e\n"
    + FUNCTION
    + r"""
DISTRO=linux OS=linux NODE_VERSION=22 HAS_NODE=false
HERMES_HOME="$HOME/.hermes"
log_info() { :; }
log_success() { :; }
log_warn() { printf 'WARN %s\n' "$*"; }
uname() { echo x86_64; }
mktemp() { command mktemp -d "$TMPDIR/node.XXXXXXXX"; }
curl() {
    if [ "$3" = "-o" ]; then
        : > "$4"
    else
        echo "node-v22.1.0-linux-x64.tar.xz"
    fi
}
tar() {
    mkdir -p "$4/node-v22.1.0-linux-x64/bin"
    printf '#!/bin/sh\necho v22.1.0\n' > "$4/node-v22.1.0-linux-x64/bin/node"
    chmod +x "$4/node-v22.1.0-linux-x64/bin/node"
}
install_node
printf 'continued=%s\n' "$HAS_NODE"
printf 'PATH=%s\n' "$PATH"
"""
)


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "POSIX bash required")
class HermesNodeLocalBinFailureTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        self.tmp = self.home / "tmp"
        self.tmp.mkdir()
        self.local = self.home / ".local"
        self.local.mkdir()

    def _run(self) -> subprocess.CompletedProcess[str]:
        env = {
            "HOME": str(self.home),
            "PATH": os.environ["PATH"],
            "TMPDIR": str(self.tmp),
        }
        return subprocess.run(
            ["bash", "-c", DRIVER],
            cwd=self.home,
            env=env,
            text=True,
            capture_output=True,
            timeout=10,
        )

    def _assert_managed_node_kept(self, result: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("continued=true", result.stdout)
        self.assertIn("Could not create", result.stdout)
        self.assertTrue((self.home / ".hermes" / "node" / "bin" / "node").is_file())
        managed = str(self.home / ".hermes" / "node" / "bin")
        path_line = next(
            line for line in result.stdout.splitlines() if line.startswith("PATH=")
        )
        self.assertTrue(path_line.split("=", 1)[1].startswith(managed + os.pathsep))
        self.assertEqual(list(self.tmp.iterdir()), [])

    def test_regular_file_at_local_bin_warns_and_keeps_managed_node(self) -> None:
        blocker = self.local / "bin"
        blocker.write_text("not a directory\n", encoding="utf-8")
        result = self._run()
        self._assert_managed_node_kept(result)
        self.assertEqual(blocker.read_text(encoding="utf-8"), "not a directory\n")
        self.assertEqual([entry.name for entry in self.local.iterdir()], ["bin"])

    def test_dangling_symlink_at_local_bin_warns_and_keeps_managed_node(self) -> None:
        blocker = self.local / "bin"
        blocker.symlink_to(self.home / "missing-dir")
        result = self._run()
        self._assert_managed_node_kept(result)
        self.assertTrue(blocker.is_symlink())
        self.assertEqual(os.readlink(blocker), str(self.home / "missing-dir"))
        self.assertEqual([entry.name for entry in self.local.iterdir()], ["bin"])

    @unittest.skipIf(os.geteuid() == 0, "root can write read-only fixtures")
    def test_read_only_local_bin_warns_and_keeps_managed_node(self) -> None:
        link_dir = self.local / "bin"
        link_dir.mkdir()
        link_dir.chmod(0o555)
        self.addCleanup(link_dir.chmod, 0o755)
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("continued=true", result.stdout)
        self.assertIn("Could not link", result.stdout)
        self.assertTrue((self.home / ".hermes" / "node" / "bin" / "node").is_file())
        self.assertEqual([entry.name for entry in link_dir.iterdir()], [])

    def test_writable_local_bin_still_links_node_tools(self) -> None:
        link_dir = self.local / "bin"
        link_dir.mkdir()
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("continued=true", result.stdout)
        self.assertNotIn("Could not create", result.stdout)
        for tool in ("node", "npm", "npx"):
            link = link_dir / tool
            self.assertTrue(link.is_symlink(), tool)
            self.assertEqual(
                link.resolve(),
                (self.home / ".hermes" / "node" / "bin" / tool).resolve(),
            )

    def test_symlink_to_directory_local_bin_still_links_node_tools(self) -> None:
        target = self.home / "dotfiles-bin"
        target.mkdir()
        (self.local / "bin").symlink_to(target, target_is_directory=True)
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("continued=true", result.stdout)
        self.assertEqual(
            sorted(entry.name for entry in target.iterdir()),
            ["node", "npm", "npx"],
        )


if __name__ == "__main__":
    unittest.main()
