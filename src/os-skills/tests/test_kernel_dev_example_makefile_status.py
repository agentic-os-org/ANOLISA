# SPDX-License-Identifier: Apache-2.0
"""Regression tests for exact lsmod matching across all kernel-dev example Makefiles."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

EXAMPLES_DIR = Path(__file__).resolve().parents[1] / "devops/kernel-dev/examples"
MODULES = ("char_device", "hello_module", "param_module", "proc_module")


class KernelDevExampleMakefileStatusTests(unittest.TestCase):
    def _run_status(self, module_name: str, lsmod_output: str) -> subprocess.CompletedProcess:
        makefile = EXAMPLES_DIR / module_name / "Makefile"
        with tempfile.TemporaryDirectory() as tmp:
            bindir = Path(tmp)
            lsmod = bindir / "lsmod"
            lsmod.write_text(f"#!/bin/sh\nprintf '%s' '{lsmod_output}'\n", encoding="utf-8")
            lsmod.chmod(0o755)
            dmesg = bindir / "dmesg"
            dmesg.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            dmesg.chmod(0o755)
            env = dict(os.environ, PATH=f"{bindir}:{os.environ.get('PATH', '')}")
            return subprocess.run(
                ["make", "-f", str(makefile), "status", "KERNEL_DIR=/tmp"],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
            )

    def test_prefix_similar_module_not_reported_loaded_in_any_example(self):
        for mod in MODULES:
            with self.subTest(module=mod):
                res = self._run_status(mod, f"{mod}2 16384 0\n")
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertIn("Module is not loaded", res.stdout)
                self.assertNotIn("Module is loaded", res.stdout)

    def test_exact_module_name_reported_loaded_without_prefix_noise(self):
        for mod in MODULES:
            with self.subTest(module=mod):
                res = self._run_status(mod, f"{mod} 16384 0\n{mod}2 16384 0\n")
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertIn("Module is loaded", res.stdout)
                self.assertIn(f"{mod} 16384 0", res.stdout)
                self.assertNotIn(f"{mod}2", res.stdout)


if __name__ == "__main__":
    unittest.main()
