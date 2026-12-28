#!/usr/bin/env python3
"""Regression tests for kernel-dev path overrides.

build-kernel.sh accepted control characters in OUTPUT_DIR, WORK_DIR,
LOG_FILE and BOOT_CONFIG_DIR. These tests drive the real script and
assert early rejection before any build step runs.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUILD_KERNEL_SH = ROOT / "devops/kernel-dev/scripts/build-kernel.sh"
BASH = shutil.which("bash") or "/bin/bash"


@unittest.skipUnless(os.name == "posix" and Path(BASH).is_file(), "POSIX bash required")
class BuildKernelPathOverrideTests(unittest.TestCase):
    def _run_status(self, overrides: dict[str, str]) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        for name in ("OUTPUT_DIR", "WORK_DIR", "LOG_FILE", "BOOT_CONFIG_DIR"):
            env.pop(name, None)
        env.update(overrides)
        return subprocess.run(
            [BASH, str(BUILD_KERNEL_SH), "status"],
            env=env,
            text=True,
            capture_output=True,
            timeout=30,
            check=False,
        )

    def test_control_char_path_overrides_are_rejected(self) -> None:
        for name in ("OUTPUT_DIR", "WORK_DIR", "LOG_FILE", "BOOT_CONFIG_DIR"):
            for value in (
                "bad\rINJECTED",
                "bad\x1b[31mINJECTED",
                "bad\tINJECTED",
                "bad\u0085INJECTED",
            ):
                with self.subTest(name=name, value=value):
                    proc = self._run_status({name: value})
                    output = proc.stdout + proc.stderr
                    self.assertNotEqual(proc.returncode, 0, output)
                    self.assertIn(
                        f"Path override {name} must not contain control characters",
                        output,
                    )
                    self.assertNotIn("INJECTED", output)

    def test_plain_path_overrides_still_run_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc = self._run_status(
                {
                    "OUTPUT_DIR": str(root / "rpmbuild"),
                    "WORK_DIR": str(root / "upstream-kernel"),
                    "LOG_FILE": str(root / "build.log"),
                    "BOOT_CONFIG_DIR": str(root / "boot"),
                }
            )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("Build Status", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
