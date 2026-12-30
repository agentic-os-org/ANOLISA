#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for device/proc entry resolution in test-module.sh.

test-module.sh checked /dev/$MODULE_NAME and /proc/$MODULE_NAME, but the
char_device and proc_module examples create /dev/chardev and /proc/hello_proc.
The script is driven through a path-redirected copy under a hermetic mock PATH.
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

SCRIPT = Path(__file__).resolve().parents[1] / "devops" / "kernel-dev" / "scripts" / "test-module.sh"
ROOT_CHECK = re.compile(r'^if \[ "\$EUID" -ne 0 \]; then[ \t]*$', re.MULTILINE)


def _write(path, body, mode=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    if mode:
        path.chmod(mode)


class TestModuleEntryResolution(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not SCRIPT.is_file():
            raise unittest.SkipTest("missing script: %s" % SCRIPT)
        cls.bash = shutil.which("bash")
        if not cls.bash:
            raise unittest.SkipTest("bash not available")

    def _run(self, module_name, *, makefile=None, source=None,
             device_entries=(), proc_entries=()):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            bindir = root / "bin"
            loaded = root / "loaded"
            kernel_name = module_name.replace("-", "_")
            stubs = {
                "insmod": '#!/bin/bash\n[ ! -f "%s" ] || exit 1\n: > "%s"\n' % (loaded, loaded),
                "lsmod": '#!/bin/bash\n[ ! -f "%s" ] || printf \'%%s 16384 0 - Live\\n\' "%s"\n'
                         % (loaded, kernel_name),
                "rmmod": '#!/bin/bash\nrm -f "%s"\n' % loaded,
                "modinfo": "#!/bin/bash\nexit 0\n",
                "dmesg": "#!/bin/bash\nexit 0\n",
                "sleep": "#!/bin/bash\nexit 0\n",
            }
            for name, body in stubs.items():
                _write(bindir / name, body, 0o755)

            scripts = root / "scripts"
            scripts.mkdir()
            source_text, count = ROOT_CHECK.subn("if false; then", SCRIPT.read_text(encoding="utf-8"))
            self.assertEqual(count, 1, "root check not found in test-module.sh")
            source_text = source_text.replace(
                'DEVICE_FILE="/dev/${DEVICE_NAME}"', 'DEVICE_FILE="%s/dev/${DEVICE_NAME}"' % root
            ).replace(
                'PROC_FILE="/proc/${PROC_NAME}"', 'PROC_FILE="%s/proc/${PROC_NAME}"' % root
            ).replace('[ -c "$DEVICE_FILE" ]', '[ -e "$DEVICE_FILE" ]')
            test_script = scripts / "test-module.sh"
            _write(test_script, source_text, 0o755)

            example = root / "examples" / module_name
            example.mkdir(parents=True)
            (example / ("%s.ko" % module_name)).write_bytes(b"stub")
            if makefile is not None:
                _write(example / "Makefile", makefile)
            if source is not None:
                _write(example / ("%s.c" % module_name), source)
            for name in device_entries:
                _write(root / "dev" / name, "device\n")
            for name in proc_entries:
                _write(root / "proc" / name, "proc\n")

            env = dict(os.environ)
            env["PATH"] = "%s%s%s" % (bindir, os.pathsep, env.get("PATH", "/usr/bin:/bin"))
            env["LC_ALL"] = "C"
            return subprocess.run(
                [self.bash, str(test_script), module_name],
                cwd=str(root), env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30,
            )

    def test_char_device_resolves_dev_chardev_from_makefile(self):
        proc = self._run("char_device", makefile="DEVICE_NAME := chardev\n",
                         source='#define DEVICE_NAME "chardev"\n', device_entries=("chardev",))
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, output)
        self.assertIn("Character device found:", output)
        self.assertIn("dev/chardev", output)
        self.assertNotIn("No device or proc entry", output)

    def test_proc_module_resolves_proc_hello_proc_from_makefile(self):
        proc = self._run("proc_module", makefile="PROC_NAME := hello_proc\n",
                         source='#define PROC_NAME "hello_proc"\n', proc_entries=("hello_proc",))
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, output)
        self.assertIn("Proc entry found:", output)
        self.assertIn("proc/hello_proc", output)
        self.assertNotIn("No device or proc entry", output)

    def test_char_device_missing_entry_fails(self):
        proc = self._run("char_device", makefile="DEVICE_NAME := chardev\n",
                         source='#define DEVICE_NAME "chardev"\n')
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, output)
        self.assertIn("Expected device entry not found", output)
        self.assertIn("dev/chardev", output)
        self.assertNotIn("All tests passed", output)

    def test_proc_module_missing_entry_fails(self):
        proc = self._run("proc_module", makefile="PROC_NAME := hello_proc\n",
                         source='#define PROC_NAME "hello_proc"\n')
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, output)
        self.assertIn("Expected proc entry not found", output)
        self.assertIn("proc/hello_proc", output)
        self.assertNotIn("All tests passed", output)

    def test_source_define_used_when_makefile_omits_entry_name(self):
        proc = self._run("char_device", makefile="obj-m += char_device.o\n",
                         source='#define DEVICE_NAME "chardev"\n', device_entries=("chardev",))
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, output)
        self.assertIn("dev/chardev", output)

    def test_hello_module_without_entry_stays_informational(self):
        proc = self._run("hello_module", makefile="obj-m += hello_module.o\n",
                         source="#include <linux/module.h>\n")
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, output)
        self.assertIn("No device or proc entry (this may be normal)", output)
        self.assertNotIn("Expected device or proc entry", output)

    def test_device_entry_escape_sequence_is_printed_literally(self):
        name = r"chardev\033[31mred"
        proc = self._run("char_device", makefile=f"DEVICE_NAME := {name}\n",
                         device_entries=(name,))
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, output)
        lines = [line for line in proc.stdout.splitlines()
                 if "Character device found:" in line]
        self.assertEqual(len(lines), 1, output)
        self.assertIn(name, lines[0])
        self.assertNotIn("\x1b[31m", lines[0])

    def test_missing_device_entry_newline_escape_stays_on_one_line(self):
        name = r"chardev\nnext"
        proc = self._run("char_device", makefile=f"DEVICE_NAME := {name}\n")
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, output)
        lines = [line for line in proc.stdout.splitlines()
                 if "Expected device entry not found:" in line]
        self.assertEqual(len(lines), 1, output)
        self.assertIn(name, lines[0])

    def test_proc_entry_escape_sequence_is_printed_literally(self):
        name = r"hello_proc\033[31mred"
        proc = self._run("proc_module", makefile=f"PROC_NAME := {name}\n",
                         proc_entries=(name,))
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, output)
        lines = [line for line in proc.stdout.splitlines()
                 if "Proc entry found:" in line]
        self.assertEqual(len(lines), 1, output)
        self.assertIn(name, lines[0])
        self.assertNotIn("\x1b[31m", lines[0])

    def test_missing_proc_entry_backslash_c_is_not_truncated(self):
        name = r"hello_proc\c"
        proc = self._run("proc_module", makefile=f"PROC_NAME := {name}\n")
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, output)
        lines = [line for line in proc.stdout.splitlines()
                 if "Expected proc entry not found:" in line]
        self.assertEqual(len(lines), 1, output)
        self.assertIn(name, lines[0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
