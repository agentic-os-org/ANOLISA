#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""test-module.sh must print rejected names and missing paths literally.

`echo -e` interpreted backslash escapes in the interpolated module name and
module path, so `\\c` truncated the diagnostic and `\\n` or `\\033[31m`
injected newlines and terminal escapes into the error output.
"""

from __future__ import annotations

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
RED = "\x1b[0;31m"
RESET = "\x1b[0m"
ESCAPE_NAMES = (
    "\\c",
    "bad\\cname",
    "bad\\nname",
    "bad\\tname",
    "bad\\rname",
    "bad\\aname",
    "bad\\bname",
    "bad\\vname",
    "bad\\fname",
    "bad\\033[31mred",
    "bad\\x1b[2Jclear",
    "bad\\e[31mred",
    "bad\\E[31mred",
    "bad\\\\name",
)


class TestModuleDiagnosticEscapes(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bash = shutil.which("bash")
        if not cls.bash:
            raise unittest.SkipTest("bash not available")

    def _run(self, script: Path, name: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [self.bash, str(script), name],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
        )

    def _copy_script(self, root: Path) -> Path:
        (root / "scripts").mkdir(parents=True)
        script = root / "scripts" / "test-module.sh"
        shutil.copy2(SCRIPT, script)
        return script

    def test_invalid_module_name_escapes_are_printed_literally(self) -> None:
        for name in ESCAPE_NAMES:
            with self.subTest(name=name):
                result = self._run(SCRIPT, name)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(
                    result.stderr,
                    f"{RED}✗ Invalid module name: {name}{RESET}\n",
                )

    def test_invalid_module_name_error_stays_on_one_line(self) -> None:
        for name in ESCAPE_NAMES:
            with self.subTest(name=name):
                result = self._run(SCRIPT, name)
                self.assertEqual(len(result.stderr.splitlines()), 1, repr(result.stderr))
                self.assertTrue(result.stderr.endswith(f"{RESET}\n"), repr(result.stderr))

    def test_missing_module_path_escapes_are_printed_literally(self) -> None:
        for dirname in ("bad\\cdir", "bad\\ndir", "bad\\033[31mdir"):
            with self.subTest(dirname=dirname):
                with tempfile.TemporaryDirectory() as tmp:
                    tree = Path(tmp) / dirname
                    script = self._copy_script(tree)
                    result = self._run(script, "hello_module")
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    expected = str(tree / "scripts" / "hello_module.ko")
                    self.assertIn(
                        f"{RED}✗ Module file not found: {expected}{RESET}\n",
                        result.stdout,
                    )
                    self.assertIn("Please compile the module first: make\n", result.stdout)

    def test_missing_module_path_error_stays_on_one_line(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp) / "bad\\ndir"
            script = self._copy_script(tree)
            result = self._run(script, "hello_module")
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            lines = result.stdout.splitlines()
            self.assertEqual(
                [line for line in lines if "Module file not found" in line],
                [f"{RED}✗ Module file not found: {tree / 'scripts' / 'hello_module.ko'}{RESET}"],
            )

    def test_valid_module_name_keeps_color_codes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp) / "kernel-dev"
            script = self._copy_script(tree)
            result = self._run(script, "hello_module")
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn(f"{RED}✗ Module file not found:", result.stdout)
            self.assertIn(f"{RESET}\n", result.stdout)

    def test_valid_module_name_with_hyphen_is_still_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp) / "kernel-dev"
            script = self._copy_script(tree)
            result = self._run(script, "my-driver")
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertNotIn("Invalid module name", result.stderr)
            self.assertIn("Module file not found: ", result.stdout)

    def test_invalid_module_name_writes_only_to_stderr(self) -> None:
        for name in ("\\c", "bad\\nname", "-f"):
            with self.subTest(name=name):
                result = self._run(SCRIPT, name)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertEqual(
                    result.stderr,
                    f"{RED}✗ Invalid module name: {name}{RESET}\n",
                )

    def test_missing_module_path_writes_only_to_stdout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp) / "bad\\cdir"
            script = self._copy_script(tree)
            result = self._run(script, "hello_module")
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertNotIn("Module file not found", result.stderr)
            self.assertIn("Module file not found: ", result.stdout)


if __name__ == "__main__":
    unittest.main()
