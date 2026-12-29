#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Device and proc entry paths in test-module.sh must print literally."""

from __future__ import annotations

import os
import re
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
ROOT_CHECK = re.compile(r'^if \[ "\$EUID" -ne 0 \]; then[ \t]*$', re.MULTILINE)
GREEN = "\x1b[0;32m"
RED = "\x1b[0;31m"
RESET = "\x1b[0m"


def _write(path: Path, body: str, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    if mode:
        path.chmod(mode)


class TestModuleEntryEscapes(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not SCRIPT.is_file():
            raise unittest.SkipTest("missing script: %s" % SCRIPT)
        cls.bash = shutil.which("bash")
        if not cls.bash:
            raise unittest.SkipTest("bash not available")

    def _run(
        self,
        module_name: str,
        *,
        makefile: str,
        source: str,
        device_entries: tuple[str, ...] = (),
        proc_entries: tuple[str, ...] = (),
    ) -> tuple[subprocess.CompletedProcess, str]:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            bindir = root / "bin"
            loaded = root / "loaded"
            kernel_name = module_name.replace("-", "_")
            stubs = {
                "insmod": '#!/bin/bash\n[ ! -f "%s" ] || exit 1\n: > "%s"\n'
                % (loaded, loaded),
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
            source_text, count = ROOT_CHECK.subn(
                "if false; then", SCRIPT.read_text(encoding="utf-8")
            )
            self.assertEqual(count, 1, "root check not found in test-module.sh")
            source_text = source_text.replace(
                'DEVICE_FILE="/dev/${DEVICE_NAME}"',
                'DEVICE_FILE="%s/dev/${DEVICE_NAME}"' % root,
            ).replace(
                'PROC_FILE="/proc/${PROC_NAME}"',
                'PROC_FILE="%s/proc/${PROC_NAME}"' % root,
            ).replace('[ -c "$DEVICE_FILE" ]', '[ -e "$DEVICE_FILE" ]')
            test_script = scripts / "test-module.sh"
            _write(test_script, source_text, 0o755)

            example = root / "examples" / module_name
            example.mkdir(parents=True)
            (example / ("%s.ko" % module_name)).write_bytes(b"stub")
            _write(example / "Makefile", makefile)
            _write(example / ("%s.c" % module_name), source)
            for name in device_entries:
                _write(root / "dev" / name, "device\n")
            for name in proc_entries:
                _write(root / "proc" / name, "proc\n")

            env = dict(os.environ)
            env["PATH"] = "%s%s%s" % (
                bindir,
                os.pathsep,
                env.get("PATH", "/usr/bin:/bin"),
            )
            env["LC_ALL"] = "C"
            result = subprocess.run(
                [self.bash, str(test_script), module_name],
                cwd=str(root),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=30,
            )
            return result, str(root)

    def test_found_device_path_escape_is_printed_literally(self) -> None:
        name = r"chardev\033[31mred"
        result, root = self._run(
            "char_device",
            makefile="DEVICE_NAME := %s\n" % name,
            source='#define DEVICE_NAME "%s"\n' % name,
            device_entries=(name,),
        )
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        self.assertIn(
            "%s✓%s Character device found: %s/dev/%s" % (GREEN, RESET, root, name),
            result.stdout,
        )
        self.assertNotIn("\x1b[31m", result.stdout)

    def test_found_proc_path_escape_is_printed_literally(self) -> None:
        name = r"hello_proc\033[31mred"
        result, root = self._run(
            "proc_module",
            makefile="PROC_NAME := %s\n" % name,
            source='#define PROC_NAME "%s"\n' % name,
            proc_entries=(name,),
        )
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        self.assertIn(
            "%s✓%s Proc entry found: %s/proc/%s" % (GREEN, RESET, root, name),
            result.stdout,
        )
        self.assertNotIn("\x1b[31m", result.stdout)

    def test_missing_proc_path_escape_is_not_truncated(self) -> None:
        name = r"hello_proc\c"
        result, root = self._run(
            "proc_module",
            makefile="PROC_NAME := %s\n" % name,
            source='#define PROC_NAME "%s"\n' % name,
        )
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 1, output)
        self.assertIn(
            "%s✗%s Expected proc entry not found: %s/proc/%s\n"
            % (RED, RESET, root, name),
            result.stdout,
        )

    def test_missing_device_path_escape_keeps_newline(self) -> None:
        name = r"chardev\nnext"
        result, root = self._run(
            "char_device",
            makefile="DEVICE_NAME := %s\n" % name,
            source='#define DEVICE_NAME "%s"\n' % name,
        )
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 1, output)
        self.assertIn(
            "%s✗%s Expected device entry not found: %s/dev/%s\n"
            % (RED, RESET, root, name),
            result.stdout,
        )


if __name__ == "__main__":
    unittest.main()
