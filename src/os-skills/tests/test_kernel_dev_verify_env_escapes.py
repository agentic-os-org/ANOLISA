#!/usr/bin/env python3
"""Regression tests for literal output in kernel-dev verify-env.sh.

verify-env.sh check helpers used echo -e, which interpreted backslash
escapes in KERNEL_BUILD_DIR paths and tool version banners. These tests
drive the hermetic harness from test_kernel_dev_verify_env.py and assert
that paths, versions, and color prefixes are emitted literally.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_kernel_dev_verify_env import run_verify_env


class TestKernelDevVerifyEnvEscapes(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        import shutil

        cls.bash = shutil.which("bash")
        if not cls.bash:
            raise unittest.SkipTest("bash not available")

    def _run(self, **kwargs):
        with tempfile.TemporaryDirectory() as tmp:
            return run_verify_env(Path(tmp).resolve(), self.bash, **kwargs)

    def test_build_dir_path_escapes_are_literal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            build_dir = root / "build\\n\\t\\033[31mINJECTED"
            build_dir.mkdir()
            (build_dir / "Makefile").write_text("# stub kbuild\n", encoding="utf-8")
            (build_dir / "Module.symvers").write_text("", encoding="utf-8")
            proc = run_verify_env(
                root,
                self.bash,
                build_dir_mode="valid_symlink",
                env_extra={"KERNEL_BUILD_DIR": str(build_dir)},
            )
        self.assertIn(f"Build directory exists: {build_dir}", proc.stdout)
        self.assertNotIn("\nINJECTED", proc.stdout)
        self.assertNotIn("\x1b[31mINJECTED", proc.stdout)

    def test_missing_build_dir_path_escapes_are_literal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            missing = root / "missing\\nINJECTED"
            proc = run_verify_env(
                root,
                self.bash,
                build_dir_mode="valid_symlink",
                env_extra={"KERNEL_BUILD_DIR": str(missing)},
            )
        self.assertIn(f"Build directory not found: {missing}", proc.stdout)
        self.assertNotIn("\nINJECTED", proc.stdout)

    def test_gcc_banner_escapes_are_literal(self) -> None:
        banner = "gcc (GCC) 12.3.1 \\033[31mred\\033[0m"
        proc = self._run(
            build_dir_mode="valid_symlink",
            probe=("gcc", banner, 0),
        )
        self.assertIn(f"GCC: {banner}", proc.stdout)
        self.assertNotIn("\x1b[31mred", proc.stdout)

    def test_make_banner_carriage_escape_keeps_newline(self) -> None:
        banner = "GNU Make 4.3 \\cTAIL"
        proc = self._run(
            build_dir_mode="valid_symlink",
            probe=("make", banner, 0),
        )
        self.assertIn(f"Make: {banner}\n", proc.stdout)
        self.assertIn("Kmod: kmod version 28", proc.stdout)

    def test_kmod_banner_escapes_are_literal(self) -> None:
        banner = "kmod version 28 \\t\\nTAIL"
        proc = self._run(
            build_dir_mode="valid_symlink",
            probe=("kmod", banner, 0),
        )
        self.assertIn(f"Kmod: {banner}", proc.stdout)

    def test_step_headers_keep_ansi_color(self) -> None:
        proc = self._run(build_dir_mode="valid_symlink")
        self.assertIn("\x1b[0;34mStep 1: System Information\x1b[0m", proc.stdout)
        self.assertIn("\x1b[0;34mStep 8: Test Compilation\x1b[0m", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
