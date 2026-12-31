#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for test-module.sh module-name validation and CDPATH handling."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "devops"
    / "kernel-dev"
    / "scripts"
    / "test-module.sh"
)
KERNEL_DEV_DIR = SCRIPT.parents[1]


class TestModuleValidationAndCdpath(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bash = shutil.which("bash")
        if not cls.bash:
            raise unittest.SkipTest("bash not available")

    def test_rejects_leading_dash_module_names(self) -> None:
        for name in ("-f", "--help", "-hello"):
            with self.subTest(name=name):
                result = subprocess.run(
                    [self.bash, str(SCRIPT), name],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("Invalid module name", result.stderr)

    def test_accepts_hyphenated_module_names_starting_with_alnum_or_underscore(self) -> None:
        for name in ("hello_module", "my-driver", "_internal_mod"):
            with self.subTest(name=name):
                result = subprocess.run(
                    [self.bash, str(SCRIPT), name],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertNotIn("Invalid module name", result.stderr)

    def test_relative_invocation_ignores_cdpath_for_module_lookup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp) / "kernel-dev"
            (tree / "scripts").mkdir(parents=True)
            shutil.copy2(SCRIPT, tree / "scripts" / "test-module.sh")
            env = dict(os.environ)
            env["CDPATH"] = "."
            result = subprocess.run(
                [self.bash, "scripts/test-module.sh", "hello_module"],
                cwd=tree,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=15,
            )
            expected_path = str(tree.resolve() / "scripts" / "hello_module.ko")
            self.assertIn(f"Path:   {expected_path}", result.stdout)
            self.assertNotIn("scripts\n", result.stdout)
            # Without root the script exits 1 either at missing .ko or root check.
            self.assertEqual(result.returncode, 1)


if __name__ == "__main__":
    unittest.main()
