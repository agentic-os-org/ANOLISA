#!/usr/bin/env python3
"""Regression tests for control characters in kernel-dev verify-env.sh.

verify-env.sh rejected only newlines in KERNEL_BUILD_DIR. Carriage returns,
ESC, tabs, and other control characters were accepted and printed to the
terminal. These tests drive the hermetic harness from
test_kernel_dev_verify_env.py and assert that all control characters are
rejected before the path is printed or make is invoked.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_kernel_dev_verify_env import run_verify_env


class TestKernelDevVerifyEnvControl(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        import shutil

        cls.bash = shutil.which("bash")
        if not cls.bash:
            raise unittest.SkipTest("bash not available")

    def _run_with_build_dir(self, build_dir: Path, **kwargs):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            target = root / build_dir.name
            target.mkdir()
            (target / "Makefile").write_text("# stub kbuild\n", encoding="utf-8")
            (target / "Module.symvers").write_text("", encoding="utf-8")
            return run_verify_env(
                root,
                self.bash,
                build_dir_mode="valid_symlink",
                env_extra={"KERNEL_BUILD_DIR": str(target)},
                **kwargs,
            )

    def test_carriage_return_build_dir_is_rejected(self) -> None:
        proc = self._run_with_build_dir(Path("build\rINJECTED"))
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("must not contain newlines or control characters", proc.stdout)
        self.assertNotIn("Build directory exists:", proc.stdout)

    def test_escape_build_dir_is_rejected(self) -> None:
        proc = self._run_with_build_dir(Path("build\x1b[31mINJECTED"))
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("must not contain newlines or control characters", proc.stdout)
        self.assertNotIn("Build directory exists:", proc.stdout)

    def test_tab_build_dir_is_rejected(self) -> None:
        proc = self._run_with_build_dir(Path("build\tINJECTED"))
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("must not contain newlines or control characters", proc.stdout)
        self.assertNotIn("Build directory exists:", proc.stdout)

    def test_missing_control_char_build_dir_is_rejected_before_lookup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            missing = root / "missing\rINJECTED"
            proc = run_verify_env(
                root,
                self.bash,
                build_dir_mode="valid_symlink",
                env_extra={"KERNEL_BUILD_DIR": str(missing)},
            )
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("must not contain newlines or control characters", proc.stdout)
        self.assertNotIn("Build directory not found:", proc.stdout)

    def test_control_char_build_dir_does_not_invoke_make(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            target = root / "build\rINJECTED"
            target.mkdir()
            (target / "Makefile").write_text("# stub kbuild\n", encoding="utf-8")
            log = root / "make.log"
            proc = run_verify_env(
                root,
                self.bash,
                build_dir_mode="valid_symlink",
                env_extra={"KERNEL_BUILD_DIR": str(target)},
                make_log=log,
            )
            self.assertFalse(log.exists(), "make invoked for control-char build dir")
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_control_char_symlink_target_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proc = run_verify_env(
                root, self.bash, build_dir_mode="symlink_target_with_newline"
            )
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("must not contain newlines or control characters", proc.stdout)
        self.assertNotIn("Build directory exists:", proc.stdout)
        self.assertNotIn("INJECTED", proc.stdout)

    def test_c1_control_build_dir_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            missing = root / "missing\u009b[31m"
            proc = run_verify_env(
                root,
                self.bash,
                build_dir_mode="valid_symlink",
                env_extra={"KERNEL_BUILD_DIR": str(missing)},
            )
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("must not contain newlines or control characters", proc.stdout)
        self.assertNotIn("Build directory not found:", proc.stdout)

    @unittest.skipIf(os.name == "nt", "raw byte environment values are POSIX-only")
    def test_raw_c1_byte_build_dir_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            raw = os.fsdecode(b"missing\x9b[31m")
            proc = run_verify_env(
                root,
                self.bash,
                build_dir_mode="valid_symlink",
                env_extra={"KERNEL_BUILD_DIR": raw},
            )
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("must not contain newlines or control characters", proc.stdout)
        self.assertNotIn("Build directory not found:", proc.stdout)

    @unittest.skipIf(os.name == "nt", "raw byte environment values are POSIX-only")
    def test_invalid_utf8_build_dir_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            raw = os.fsdecode(b"missing\xff[31m")
            proc = run_verify_env(
                root,
                self.bash,
                build_dir_mode="valid_symlink",
                env_extra={"KERNEL_BUILD_DIR": raw},
            )
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("must not contain newlines or control characters", proc.stdout)
        self.assertNotIn("Build directory not found:", proc.stdout)

    def test_valid_utf8_build_dir_is_not_rejected_as_control(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            missing = root / "missing-\u00e9"
            proc = run_verify_env(
                root,
                self.bash,
                build_dir_mode="valid_symlink",
                env_extra={"KERNEL_BUILD_DIR": str(missing)},
            )
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("must not contain newlines or control characters", proc.stdout)
        self.assertIn("Build directory not found:", proc.stdout)

    def test_multiline_kernel_release_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proc = run_verify_env(
                root,
                self.bash,
                build_dir_mode="valid_symlink",
                uname_release="6.6.102-5.3.1.alnx4.x86_64\n5.10.0-INJECTED",
            )
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(
            "Failed to detect valid running kernel version (uname -r)", proc.stdout
        )

    def test_multiline_host_architecture_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proc = run_verify_env(
                root,
                self.bash,
                build_dir_mode="valid_symlink",
                uname_machine="x86_64\n5.10.0-INJECTED",
            )
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("Architecture supported (x86_64)", proc.stdout)
        self.assertIn("Unsupported architecture", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
