#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for literal tool version output in kernel-dev setup.sh."""

import importlib.util
import os
import shutil
import tempfile
import unittest
from pathlib import Path

BASE = Path(__file__).with_name("test_kernel_dev_setup.py")
spec = importlib.util.spec_from_file_location("kernel_dev_setup_base", BASE)
base = importlib.util.module_from_spec(spec)
spec.loader.exec_module(base)


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "requires POSIX bash")
class SetupVersionEscapeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bash = shutil.which("bash") or "bash"

    def test_backslash_escapes_in_tool_versions_are_printed_literally(self) -> None:
        gcc_stub = "#!/bin/sh\nprintf '%s\\n' 'gcc (GCC) 12.3.1 \\033[31mred\\033[0m'\n"
        make_stub = "#!/bin/sh\nprintf '%s\\n' 'GNU Make 4.3 \\cTAIL'\n"
        kmod_stub = "#!/bin/sh\nprintf '%s\\n' 'kmod version 28 \\033[31mred\\033[0m'\n"
        with tempfile.TemporaryDirectory() as tmp:
            proc = base.run_setup(
                Path(tmp),
                with_gcc=True,
                bash=self.bash,
                gcc_stub=gcc_stub,
                make_stub=make_stub,
                kmod_stub=kmod_stub,
            )
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, output)
        self.assertNotIn("\x1b[31m", proc.stdout)
        lines = proc.stdout.splitlines()
        self.assertTrue(
            any(line.endswith(r"Compiler: gcc (GCC) 12.3.1 \033[31mred\033[0m") for line in lines),
            lines,
        )
        self.assertTrue(
            any(line.endswith(r"Make: GNU Make 4.3 \cTAIL") for line in lines),
            lines,
        )
        self.assertTrue(
            any(line.endswith(r"Kmod: kmod version 28 \033[31mred\033[0m") for line in lines),
            lines,
        )

    def test_backslash_escape_in_unsupported_architecture_is_printed_literally(self) -> None:
        uname_stub = (
            "#!/bin/sh\n"
            "case \"$1\" in\n"
            "  -m) printf '%s\\n' 'bad\\carch' ;;\n"
            "  -r) echo 6.6.102-5.3.1.alnx4.x86_64 ;;\n"
            "  *) echo Linux ;;\n"
            "esac\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            proc = base.run_setup(
                Path(tmp), with_gcc=True, bash=self.bash, uname_stub=uname_stub
            )
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, output)
        self.assertIn(r"Unsupported architecture: bad\carch", proc.stdout)
        self.assertTrue(
            any(line.endswith(r"Unsupported architecture: bad\carch") for line in proc.stdout.splitlines()),
            proc.stdout,
        )

    def test_missing_tool_not_found_lines_stay_on_stdout(self) -> None:
        cases = (
            ("gcc", {"with_gcc": False}, "gcc not found"),
            ("make", {"with_gcc": True, "with_make": False}, "make not found"),
            ("kmod", {"with_gcc": True, "with_make": True, "with_kmod": False}, "kmod not found"),
        )
        for label, kwargs, message in cases:
            with self.subTest(tool=label), tempfile.TemporaryDirectory() as tmp:
                proc = base.run_setup(Path(tmp), bash=self.bash, **kwargs)
                output = proc.stdout + proc.stderr
                self.assertEqual(proc.returncode, 1, output)
                self.assertIn(message, proc.stdout)
                self.assertNotIn(message, proc.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
