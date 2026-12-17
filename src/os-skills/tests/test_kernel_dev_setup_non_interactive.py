#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for non-interactive EOF and minimal os-release in kernel-dev/scripts/setup.sh."""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "devops" / "kernel-dev" / "scripts" / "setup.sh"


class TestKernelDevSetupEdgeCases(unittest.TestCase):
    def _prep(self, root: Path, os_release_text: str):
        # Redirect /etc/os-release and /lib/modules via local copy like test_kernel_dev_setup.py
        bindir = root / "bin"
        bindir.mkdir()
        etc = root / "etc"
        etc.mkdir()
        (etc / "os-release").write_text(os_release_text, encoding="utf-8")
        kver = "6.6.102-test.x86_64"
        bdir = root / "lib/modules" / kver / "build"
        bdir.mkdir(parents=True)
        (bdir / "Makefile").write_text("# stub\n", encoding="utf-8")

        for name, body in (
            ("uname", f"#!/bin/sh\ncase \"$1\" in -m) echo x86_64;; -r) echo {kver};; esac\n"),
            ("yum", "#!/bin/sh\nexit 0\n"),
            ("sudo", "#!/bin/sh\nexec \"$@\"\n"),
            ("gcc", "#!/bin/sh\necho \"gcc (GCC) 12.3.1\"\n"),
        ):
            p = bindir / name
            p.write_text(body, encoding="utf-8")
            p.chmod(0o755)
        for tool in ("grep", "cut", "head", "readlink"):
            real = shutil.which(tool)
            if real:
                os.symlink(real, bindir / tool)

        copy = root / "setup.sh"
        txt = SCRIPT.read_text(encoding="utf-8")
        txt = txt.replace("/etc/os-release", str(etc / "os-release"))
        txt = txt.replace("/lib/modules/", str(root / "lib/modules") + "/")
        copy.write_text(txt, encoding="utf-8")
        copy.chmod(0o755)
        return copy, bindir

    def test_alinux_without_pretty_name_succeeds(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script, bindir = self._prep(root, 'ID="alinux"\nVERSION_ID="4.0"\n')
            res = subprocess.run(
                ["bash", str(script)],
                env={"PATH": f"{bindir}:/bin:/usr/bin", "HOME": str(root)},
                input="",
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("Setup Complete!", res.stdout)

    def test_non_alinux_eof_prints_clear_abort_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script, bindir = self._prep(root, 'ID="ubuntu"\nPRETTY_NAME="Ubuntu 24.04"\n')
            res = subprocess.run(
                ["bash", str(script)],
                env={"PATH": f"{bindir}:/bin:/usr/bin", "HOME": str(root)},
                input="",
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 1)
            self.assertIn("Aborted", res.stderr)

    def test_non_alinux_interactive_y_compatibility(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script, bindir = self._prep(root, 'ID="ubuntu"\nPRETTY_NAME="Ubuntu 24.04"\n')
            res = subprocess.run(
                ["bash", str(script)],
                env={"PATH": f"{bindir}:/bin:/usr/bin", "HOME": str(root)},
                input="y\n",
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_non_alinux_interactive_n_counterexample(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script, bindir = self._prep(root, 'ID="ubuntu"\nPRETTY_NAME="Ubuntu 24.04"\n')
            res = subprocess.run(
                ["bash", str(script)],
                env={"PATH": f"{bindir}:/bin:/usr/bin", "HOME": str(root)},
                input="n\n",
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 1)
            self.assertNotIn("Aborted:", res.stderr)


if __name__ == "__main__":
    unittest.main()
