"""Regression test: gcc_meets_minimum parses GCC banners with nested vendor parentheses."""

from __future__ import annotations

import os
import shutil
import subprocess
import unittest
from pathlib import Path

PACKAGES_SH = (
    Path(__file__).resolve().parents[1]
    / "devops"
    / "kernel-dev"
    / "scripts"
    / "packages.sh"
)


class TestGccMeetsMinimumNestedParens(unittest.TestCase):
    @unittest.skipUnless(shutil.which("bash"), "bash is required")
    def test_nested_parentheses_banners(self) -> None:
        cases = [
            ("arm-none-eabi-gcc (Arm GNU Toolchain 12.3.Rel1 (Build arm-12.35)) 12.3.1 20230626", 0),
            ("gcc (GCC (Alibaba) 10.2.1) 10.2.1 20200825", 0),
            ("gcc (Ubuntu 9.5.0-1~22.04) 9.5.0", 1),
            ("arm-none-eabi-gcc (Arm GNU Toolchain 9.3.Rel1 (Build arm-9.3)) 9.3.1", 1),
            ("gcc 12.2", 0),
        ]
        for banner, expected_rc in cases:
            with self.subTest(banner=banner):
                env = dict(os.environ)
                env["TEST_GCC_BANNER"] = banner
                env["WSLENV"] = "TEST_GCC_BANNER"
                proc = subprocess.run(
                    ["bash", "-c", 'source ./packages.sh; gcc_meets_minimum "$TEST_GCC_BANNER"'],
                    cwd=str(PACKAGES_SH.parent),
                    env=env,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(proc.returncode, expected_rc, proc.stderr)


if __name__ == "__main__":
    unittest.main()
