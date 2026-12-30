#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for the KERNEL_BUILD_DIR override in kernel-dev install-deps.sh."""

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_kernel_dev_install_deps import (  # noqa: E402
    INSTALL_DEPS_SH,
    run_install_deps,
)


def _make_kbuild(directory: Path) -> Path:
    directory.mkdir(parents=True)
    (directory / "Makefile").write_text("# stub kbuild\n", encoding="utf-8")
    return directory


class TestKernelBuildDirOverride(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not INSTALL_DEPS_SH.is_file():
            raise unittest.SkipTest(f"missing script: {INSTALL_DEPS_SH}")
        cls.bash = shutil.which("bash")
        if not cls.bash:
            raise unittest.SkipTest("bash not available")

    def test_override_accepts_a_symlinked_kbuild_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            target = _make_kbuild(root / "usr" / "src" / "kernels" / "custom")
            link = root / "custom-build"
            link.symlink_to(target, target_is_directory=True)
            proc = run_install_deps(
                root,
                self.bash,
                build_dir_mode="missing",
                extra_env={"KERNEL_BUILD_DIR": str(link)},
            )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("Kernel build directory verified", proc.stdout)
        self.assertIn("Installation Complete!", proc.stdout)

    def test_override_dangling_symlink_fails_incomplete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            link = root / "custom-build"
            link.symlink_to(root / "usr" / "src" / "kernels" / "missing")
            proc = run_install_deps(
                root,
                self.bash,
                build_dir_mode="valid_symlink",
                extra_env={"KERNEL_BUILD_DIR": str(link)},
            )
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("Kernel build directory verified", proc.stdout)
        self.assertIn("symlink is broken", proc.stdout)
        self.assertIn(str(link), proc.stdout)
        self.assertIn("Installation Incomplete", proc.stdout)

    def test_override_regular_file_fails_not_a_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            target = root / "not-a-dir"
            target.write_text("file\n", encoding="utf-8")
            proc = run_install_deps(
                root,
                self.bash,
                build_dir_mode="valid_symlink",
                extra_env={"KERNEL_BUILD_DIR": str(target)},
            )
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("Kernel build directory verified", proc.stdout)
        self.assertIn("not a directory", proc.stdout)
        self.assertIn(str(target), proc.stdout)
        self.assertIn("Installation Incomplete", proc.stdout)

    def test_empty_override_keeps_the_default_build_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_install_deps(
                Path(tmp).resolve(),
                self.bash,
                build_dir_mode="valid_symlink",
                extra_env={"KERNEL_BUILD_DIR": ""},
            )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("Kernel build directory verified", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
