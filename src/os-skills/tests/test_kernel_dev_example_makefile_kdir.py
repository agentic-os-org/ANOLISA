# SPDX-License-Identifier: Apache-2.0
"""Verify kernel-dev example Makefiles require KERNEL_DIR/Makefile in check-deps."""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

EXAMPLES_DIR = Path(__file__).resolve().parents[1] / "devops/kernel-dev/examples"
EXAMPLES = ("char_device", "hello_module", "param_module", "proc_module")


@unittest.skipUnless(shutil.which("make"), "make is required")
class KernelDevExampleMakefileKdirTest(unittest.TestCase):
    def test_check_deps_rejects_kernel_dir_without_makefile(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kernel-dev-kdir-") as tmp:
            incomplete_kdir = Path(tmp) / "empty-build"
            incomplete_kdir.mkdir()
            for example in EXAMPLES:
                makefile = EXAMPLES_DIR / example / "Makefile"
                with self.subTest(example=example):
                    res = subprocess.run(
                        ["make", "-f", str(makefile), f"KERNEL_DIR={incomplete_kdir}", "check-deps"],
                        capture_output=True,
                        text=True,
                        timeout=15,
                        check=False,
                    )
                    combined = res.stdout + res.stderr
                    self.assertNotEqual(res.returncode, 0, combined)
                    self.assertIn("Kernel build directory not found or incomplete", combined)
                    self.assertIn("kernel-devel-", combined)

    def test_check_deps_accepts_kernel_dir_with_makefile(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kernel-dev-kdir-") as tmp:
            valid_kdir = Path(tmp) / "valid-build"
            valid_kdir.mkdir()
            (valid_kdir / "Makefile").write_text(".PHONY: modules\nmodules:\n\t@true\n", encoding="utf-8")
            for example in EXAMPLES:
                makefile = EXAMPLES_DIR / example / "Makefile"
                with self.subTest(example=example):
                    res = subprocess.run(
                        ["make", "-f", str(makefile), f"KERNEL_DIR={valid_kdir}", "check-deps"],
                        capture_output=True,
                        text=True,
                        timeout=15,
                        check=False,
                    )
                    self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                    self.assertIn(f"Kernel build directory: {valid_kdir}", res.stdout)


if __name__ == "__main__":
    unittest.main()
