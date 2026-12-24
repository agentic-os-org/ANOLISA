#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for literal diagnostics in kernel-dev/scripts/test-module.sh.

The script printed colored diagnostics with ``echo -e`` while interpolating
user-supplied module names and derived paths.  Backslash escapes in those
values were interpreted by ``echo -e`` instead of being printed literally:
``\\c`` truncated the error line and dropped the color reset, ``\\n`` injected
a new line, and ``\\033``/``\\x1b`` injected terminal control sequences.
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "devops"
    / "kernel-dev"
    / "scripts"
    / "test-module.sh"
)
ROOT_CHECK = re.compile(r'^if \[ "\$EUID" -ne 0 \]; then[ \t]*$', re.MULTILINE)
RED = "\x1b[0;31m"
GREEN = "\x1b[0;32m"
BLUE = "\x1b[0;34m"
NC = "\x1b[0m"


@unittest.skipIf(shutil.which("bash") is None, "bash is required")
class TestModuleDiagnostics(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bash = shutil.which("bash")

    def _run(self, *args):
        if not args:
            command = [self.bash, "-c", 'exec "$1"', "_", str(SCRIPT)]
            proc = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=15,
            )
            return subprocess.CompletedProcess(
                proc.args,
                proc.returncode,
                proc.stdout.decode("utf-8", "replace"),
                proc.stderr.decode("utf-8", "replace"),
            )
        name_file = tempfile.NamedTemporaryFile(delete=False)
        try:
            name_file.write(args[0].encode("utf-8"))
            name_file.close()
            command = [
                self.bash,
                "-c",
                'name=$(cat "$1"); exec "$2" "$name"',
                "_",
                name_file.name,
                str(SCRIPT),
            ]
            proc = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=15,
            )
        finally:
            if not name_file.closed:
                name_file.close()
            os.unlink(name_file.name)
        return subprocess.CompletedProcess(
            proc.args,
            proc.returncode,
            proc.stdout.decode("utf-8", "replace"),
            proc.stderr.decode("utf-8", "replace"),
        )

    def _assert_invalid_name(self, name):
        proc = self._run(name)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertEqual(
            proc.stderr,
            RED + "✗ Invalid module name: " + name + NC + "\n",
        )

    def test_invalid_name_with_backslash_escapes_is_printed_literally(self):
        names = [
            "\\c",
            "bad\\cname",
            "bad\\nname",
            "bad\\tname",
            "bad\\rname",
            "bad\\aname",
            "bad\\bname",
            "bad\\vname",
            "bad\\fname",
            "bad\\e[31mred",
            "bad\\E[31mred",
            "bad\\033[31mred",
            "bad\\x1b[2J",
            "bad\\0123",
            "bad\\\\name",
            "bad%s%n",
            "bad%n%s",
            "bad%%name",
        ]
        for name in names:
            with self.subTest(name=name):
                self._assert_invalid_name(name)

    def test_invalid_name_with_actual_control_characters_is_preserved(self):
        for name in ("bad\nname", "bad\tname", "bad\rname", "bad\x07name"):
            with self.subTest(name=repr(name)):
                self._assert_invalid_name(name)

    def test_invalid_names_with_path_and_glob_metacharacters_are_rejected(self):
        names = [
            "../../evil",
            "sub/mod",
            ".",
            "..",
            "hello.mod",
            "bad*",
            "-f",
            "--help",
            "bad name",
        ]
        for name in names:
            with self.subTest(name=name):
                self._assert_invalid_name(name)

    def test_valid_names_are_not_rejected(self):
        for name in ("hello_module", "my-driver", "_internal_mod"):
            with self.subTest(name=name):
                proc = self._run(name)
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertNotIn("Invalid module name", proc.stderr)
                self.assertIn("Module file not found", proc.stdout)

    def test_missing_or_empty_name_keeps_usage_error(self):
        for args in ((), ("",)):
            with self.subTest(args=args):
                proc = self._run(*args)
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertEqual(proc.stdout, "")
                self.assertIn("Usage:", proc.stderr)

    @unittest.skipIf(os.name == "nt", "POSIX path component with backslash required")
    def test_module_file_not_found_path_with_backslash_escape_is_literal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "bad\\cdir"
            scripts = root / "scripts"
            scripts.mkdir(parents=True)
            target = scripts / "test-module.sh"
            shutil.copy2(SCRIPT, target)
            target.chmod(0o755)
            proc = subprocess.run(
                [self.bash, str(target), "missing_module"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=15,
            )
            stdout = proc.stdout.decode("utf-8", "replace")
            stderr = proc.stderr.decode("utf-8", "replace")
            self.assertEqual(proc.returncode, 1, stdout + stderr)
            expected_path = str(scripts / "missing_module.ko")
            self.assertIn(
                RED + "✗ Module file not found: " + expected_path + NC + "\n",
                stdout,
            )
            self.assertIn("Please compile the module first: make", stdout)

    def test_happy_path_output_and_colors_are_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            bindir, ko_dir = root / "bin", root / "ko"
            bindir.mkdir()
            ko_dir.mkdir()
            source = SCRIPT.read_text(encoding="utf-8")
            unprivileged, count = ROOT_CHECK.subn("if false; then", source)
            self.assertEqual(count, 1, "root check not found in test-module.sh")
            test_script = ko_dir / "test-module.sh"
            test_script.write_text(unprivileged, encoding="utf-8")
            test_script.chmod(0o755)
            (ko_dir / "hello_module.ko").write_text("stub", encoding="utf-8")
            state = root / "loaded"
            stubs = {
                "modinfo": '#!/bin/sh\necho "filename: $1"\n',
                "insmod": '#!/bin/sh\n: > "{0}"\n'.format(state),
                "rmmod": '#!/bin/sh\nrm -f "{0}"\n'.format(state),
                "lsmod": (
                    '#!/bin/sh\n[ -f "{0}" ] && echo "hello_module 16384 0"\n'
                    "exit 0\n"
                ).format(state),
                "dmesg": '#!/bin/sh\necho "[ 1.0] hello_module: init"\n',
                "sleep": "#!/bin/sh\nexit 0\n",
            }
            for name, body in stubs.items():
                stub = bindir / name
                stub.write_text(body, encoding="utf-8")
                stub.chmod(0o755)
            env = dict(os.environ)
            env["PATH"] = str(bindir) + os.pathsep + env.get("PATH", "/usr/bin:/bin")
            env["LC_ALL"] = "C"
            proc = subprocess.run(
                [self.bash, str(test_script), "hello_module"],
                cwd=str(root),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=15,
            )
            stdout = proc.stdout.decode("utf-8", "replace")
            stderr = proc.stderr.decode("utf-8", "replace")
            self.assertEqual(proc.returncode, 0, stdout + stderr)
            self.assertEqual(stderr, "")
            self.assertIn(GREEN + "✓" + NC + " Module file found", stdout)
            self.assertIn(BLUE + "Step 1: Module Information" + NC, stdout)
            self.assertIn(
                GREEN + "✓" + NC + " All tests passed for hello_module",
                stdout,
            )
            self.assertIn("[ 1.0] hello_module: init", stdout)


if __name__ == "__main__":
    unittest.main()
