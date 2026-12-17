#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for dmesg module filtering in kernel-dev/scripts/test-module.sh."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "devops" / "kernel-dev" / "scripts" / "test-module.sh"


class TestModuleDmesgFilter(unittest.TestCase):
    def _run(self, dmesg_lines: list[str], module_name: str = "hello_module") -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bindir = root / "bin"
            bindir.mkdir()
            ko_dir = root / "ko"
            ko_dir.mkdir()
            # Copy script into isolated dir next to ko so SCRIPT_DIR resolves ko
            test_script = ko_dir / "test-module.sh"
            test_script.write_text(SCRIPT.read_text(encoding="utf-8"), encoding="utf-8")
            test_script.chmod(0o755)
            (ko_dir / f"{module_name}.ko").write_text("stub", encoding="utf-8")
            dmesg_file = root / "dmesg.txt"
            dmesg_file.write_text("\n".join(dmesg_lines) + "\n", encoding="utf-8")
            state_file = root / "loaded"

            stubs = {
                "id": "#!/bin/sh\nif [ \"$1\" = \"-u\" ]; then echo 0; fi\n",
                "modinfo": "#!/bin/sh\necho \"filename: $1\"\n",
                "lsmod": f"#!/bin/sh\nif [ -f {state_file} ]; then echo \"{module_name.replace('-', '_')} 16384 0\"; fi\n",
                "insmod": f"#!/bin/sh\ntouch {state_file}\n",
                "rmmod": f"#!/bin/sh\nrm -f {state_file}\n",
                "sleep": "#!/bin/sh\nexit 0\n",
                "dmesg": f"#!/bin/sh\ncat {dmesg_file}\n",
            }
            for name, body in stubs.items():
                p = bindir / name
                p.write_text(body, encoding="utf-8")
                p.chmod(0o755)

            env = {
                "PATH": f"{bindir}:/usr/bin:/bin",
                "HOME": str(root),
                "EUID": "0",
            }
            return subprocess.run(
                ["bash", "-c", f'EUID=0 exec bash "{test_script}" "{module_name}"'],
                env=env,
                capture_output=True,
                text=True,
            )

    def test_module_logs_before_unrelated_dmesg_burst_are_preserved(self):
        lines = [f"hello_module: loaded cleanly ({i})" for i in range(3)]
        lines += [f"usb 1-1: unrelated kernel chatter {i}" for i in range(25)]
        res = self._run(lines)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("hello_module: loaded cleanly (2)", res.stdout)
        self.assertNotIn("No logs found", res.stdout)

    def test_recent_module_logs_compatibility(self):
        lines = ["unrelated boot line", "hello_module: recent init", "hello_module: recent exit"]
        res = self._run(lines)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("hello_module: recent init", res.stdout)

    def test_unrelated_prefix_and_hyphen_counterexamples_not_matched(self):
        lines = [
            "hello_module2: noise message",
            "hello_module-extra: hyphen noise message",
            "other-hello_module: prefix noise message",
        ]
        res = self._run(lines, module_name="hello_module")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertNotIn("hello_module2", res.stdout)
        self.assertNotIn("hello_module-extra", res.stdout)
        self.assertNotIn("other-hello_module", res.stdout)
        self.assertIn("No logs found", res.stdout)

    def test_regex_metacharacters_and_hyphen_normalization(self):
        res_dot = self._run(["fooXbar: unrelated dot match"], module_name="foo.bar")
        self.assertEqual(res_dot.returncode, 0, res_dot.stderr)
        self.assertNotIn("fooXbar", res_dot.stdout)
        self.assertIn("No logs found", res_dot.stdout)

        res_hyph = self._run(
            ["my-mod-v2: unrelated", "my_mod: normalized init"] + ["usb: chatter"] * 12,
            module_name="my-mod",
        )
        self.assertEqual(res_hyph.returncode, 0, res_hyph.stderr)
        self.assertIn("my_mod: normalized init", res_hyph.stdout)
        self.assertNotIn("my-mod-v2", res_hyph.stdout)


if __name__ == "__main__":
    unittest.main()
