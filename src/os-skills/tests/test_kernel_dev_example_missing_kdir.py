"""Kernel examples keep diagnostics usable without kernel headers installed."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

EXAMPLES_DIR = Path(__file__).resolve().parents[1] / "devops/kernel-dev/examples"
MODULES = ("char_device", "hello_module", "proc_module", "param_module")


@unittest.skipUnless(os.name == "posix", "POSIX shell is required")
class MissingKernelDirTest(unittest.TestCase):
    def run_target(self, module, *targets):
        make_bin = shutil.which("make")
        if make_bin is None:
            self.skipTest("make is not available")
        with tempfile.TemporaryDirectory(prefix="missing-kdir-") as directory:
            root = Path(directory)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            for name in ("lsmod", "modinfo", "sudo"):
                stub = bin_dir / name
                stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                stub.chmod(0o755)
            dmesg = bin_dir / "dmesg"
            dmesg.write_text("#!/bin/sh\necho 'example kernel log'\n", encoding="utf-8")
            dmesg.chmod(0o755)
            env = {
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                "LC_ALL": "C",
            }
            return subprocess.run(
                [
                    make_bin,
                    "-s",
                    "-f",
                    str(EXAMPLES_DIR / module / "Makefile"),
                    f"KERNEL_DIR={root / 'missing-kernel-build'}",
                    *targets,
                ],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )

    def test_non_build_targets_work_without_kernel_build_directory(self):
        for module in MODULES:
            for target in ("clean", "status", "info", "log", "unload"):
                with self.subTest(module=module, target=target):
                    result = self.run_target(module, target)
                    output = result.stdout + result.stderr
                    self.assertEqual(result.returncode, 0, output)
                    if target == "clean":
                        self.assertIn("skipping clean", output)

    def test_build_targets_still_fail_before_invoking_kernel_make(self):
        for module in MODULES:
            for target in ("all", "rebuild"):
                with self.subTest(module=module, target=target):
                    result = self.run_target(module, target)
                    output = result.stdout + result.stderr
                    self.assertNotEqual(result.returncode, 0, output)
                    self.assertIn("Kernel build directory not found", output)
                    self.assertIn("Please run: sudo yum install kernel-devel", output)

    def test_parallel_build_targets_order_check_deps_before_modules(self):
        for module in MODULES:
            for args in (("-j2",), ("-j2", "all"), ("-j2", "rebuild")):
                with self.subTest(module=module, args=args):
                    result = self.run_target(module, *args)
                    output = result.stdout + result.stderr
                    self.assertNotEqual(result.returncode, 0, output)
                    self.assertIn("Kernel build directory not found", output)
                    self.assertNotIn("No such file or directory", output)


if __name__ == "__main__":
    unittest.main()
