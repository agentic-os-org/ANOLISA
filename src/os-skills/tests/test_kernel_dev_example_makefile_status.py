# SPDX-License-Identifier: Apache-2.0
"""Regression tests for exact lsmod matching across all kernel-dev example Makefiles."""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Optional

sys.dont_write_bytecode = True

EXAMPLES_DIR = Path(__file__).resolve().parents[1] / "devops/kernel-dev/examples"
TEST_MODULE_SCRIPT = Path(__file__).resolve().parents[1] / "devops/kernel-dev/scripts/test-module.sh"
ROOT_CHECK = re.compile(r'^if \[ "\$EUID" -ne 0 \]; then[ \t]*$', re.MULTILINE)
MODULES = ("char_device", "hello_module", "param_module", "proc_module")


class KernelDevExampleMakefileStatusTests(unittest.TestCase):
    def _run_status(
        self,
        module_name: str,
        lsmod_output: str,
        dmesg_output: str = "",
        *,
        target: str = "status",
        lsmod_exit: int = 0,
        lsmod_stderr: str = "",
        lsmod_log: Optional[Path] = None,
    ) -> subprocess.CompletedProcess:
        makefile = EXAMPLES_DIR / module_name / "Makefile"
        with tempfile.TemporaryDirectory() as tmp:
            bindir = Path(tmp)
            (bindir / "lsmod.out").write_text(lsmod_output, encoding="utf-8")
            (bindir / "lsmod.err").write_text(lsmod_stderr, encoding="utf-8")
            log_line = f'echo call >> "{lsmod_log}"\n' if lsmod_log is not None else ""
            lsmod = bindir / "lsmod"
            lsmod.write_text(
                f"#!/bin/sh\n"
                f"{log_line}"
                f'cat "{bindir / "lsmod.out"}"\n'
                f'cat "{bindir / "lsmod.err"}" >&2\n'
                f"exit {lsmod_exit}\n",
                encoding="utf-8",
            )
            lsmod.chmod(0o755)
            dmesg = bindir / "dmesg"
            (bindir / "dmesg.txt").write_text(dmesg_output, encoding="utf-8")
            dmesg.write_text(f'#!/bin/sh\ncat "{bindir / "dmesg.txt"}"\n', encoding="utf-8")
            dmesg.chmod(0o755)
            env = dict(os.environ, PATH=f"{bindir}:{os.environ.get('PATH', '')}")
            return subprocess.run(
                ["make", "-f", str(makefile), target, "KERNEL_DIR=/tmp"],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
            )

    def _run_test_module(self, module_name: str, dmesg_output: str) -> subprocess.CompletedProcess:
        if shutil.which("bash") is None:
            self.skipTest("bash is required")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            bindir, dmesg_file, loaded = root / "bin", root / "dmesg.txt", root / "loaded"
            bindir.mkdir()
            dmesg_file.write_text(dmesg_output, encoding="utf-8")
            (root / f"{module_name}.ko").write_bytes(b"")
            source, count = ROOT_CHECK.subn("if false; then", TEST_MODULE_SCRIPT.read_text(encoding="utf-8"))
            self.assertEqual(count, 1)
            script = root / "test-module.sh"
            script.write_text(source, encoding="utf-8")
            script.chmod(0o755)
            for name, body in (("modinfo", "#!/bin/sh\nexit 0\n"), ("sleep", "#!/bin/sh\nexit 0\n"), ("insmod", f'#!/bin/sh\n: > "{loaded}"\n'), ("rmmod", f'#!/bin/sh\nrm -f "{loaded}"\n'), ("lsmod", f'#!/bin/sh\n[ -f "{loaded}" ] && echo "{module_name} 16384 0"\nexit 0\n'), ("dmesg", f'#!/bin/sh\ncat "{dmesg_file}"\n')):
                (bindir / name).write_text(body, encoding="utf-8")
                (bindir / name).chmod(0o755)
            env = dict(os.environ, PATH=f"{bindir}:{os.environ.get('PATH', '')}", LC_ALL="C")
            return subprocess.run(["bash", str(script), module_name], cwd=root, env=env, capture_output=True, text=True, timeout=15)

    def test_prefix_similar_module_not_reported_loaded_in_any_example(self):
        for mod in MODULES:
            with self.subTest(module=mod):
                res = self._run_status(mod, f"{mod}2 16384 0\n")
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertIn("Module is not loaded", res.stdout)
                self.assertNotIn("Module is loaded", res.stdout)

    def test_exact_module_name_reported_loaded_without_prefix_noise(self):
        for mod in MODULES:
            with self.subTest(module=mod):
                res = self._run_status(mod, f"{mod} 16384 0\n{mod}2 16384 0\n")
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertIn("Module is loaded", res.stdout)
                self.assertIn(f"{mod} 16384 0", res.stdout)
                self.assertNotIn(f"{mod}2", res.stdout)

    def test_status_and_test_module_share_bounded_dmesg_filtering_behind_bursts(self):
        for mod in MODULES:
            with self.subTest(module=mod):
                dmesg_text = "\n".join([f"[  10.100] {mod}2: sibling suffix noise", f"[  10.200] {mod}: module ready diagnostic"] + [f"[  11.{i:03d}] eth0: unrelated kernel burst {i}" for i in range(20)]) + "\n"
                for res in (self._run_status(mod, f"{mod} 16384 0\n", dmesg_output=dmesg_text), self._run_test_module(mod, dmesg_text)):
                    self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                    self.assertIn(f"{mod}: module ready diagnostic", res.stdout)
                    self.assertNotIn("sibling suffix noise", res.stdout)

    def test_status_and_test_module_both_reject_sibling_only_dmesg_entries(self):
        for mod in MODULES:
            with self.subTest(module=mod):
                dmesg_text = f"[  20.100] {mod}2: sibling suffix noise\n[  20.200] other-{mod}: sibling prefix noise\n"
                status_res, script_res = self._run_status(mod, f"{mod} 16384 0\n", dmesg_output=dmesg_text), self._run_test_module(mod, dmesg_text)
                self.assertEqual(status_res.returncode, 0, status_res.stdout + status_res.stderr)
                self.assertEqual(script_res.returncode, 0, script_res.stdout + script_res.stderr)
                self.assertIn("No recent logs found", status_res.stdout)
                self.assertIn("No logs found", script_res.stdout)
                self.assertNotIn("sibling suffix noise", script_res.stdout)
                self.assertNotIn("sibling prefix noise", script_res.stdout)

    def test_lsmod_failure_exits_nonzero_instead_of_reporting_unloaded(self):
        for mod in MODULES:
            for target in ("status", "status-after-unload"):
                with self.subTest(module=mod, target=target):
                    res = self._run_status(
                        mod,
                        "",
                        target=target,
                        lsmod_exit=2,
                        lsmod_stderr="lsmod: failed to open /proc/modules\n",
                    )
                    self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
                    self.assertIn("Failed to query loaded modules (lsmod exited 2)", res.stderr)
                    self.assertNotIn("Module is not loaded", res.stdout)
                    self.assertNotIn("Module is loaded", res.stdout)

    def test_lsmod_failure_with_partial_matching_output_still_fails(self):
        for mod in MODULES:
            with self.subTest(module=mod):
                res = self._run_status(mod, f"{mod} 16384 0\n", lsmod_exit=1)
                self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertIn("Failed to query loaded modules (lsmod exited 1)", res.stderr)
                self.assertNotIn("Module is loaded", res.stdout)

    def test_lsmod_invoked_once_and_matches_tab_delimiter(self):
        for mod in MODULES:
            with self.subTest(module=mod), tempfile.TemporaryDirectory() as tmp:
                calls = Path(tmp) / "lsmod.calls"
                res = self._run_status(mod, f"{mod}\t16384\t0\n", lsmod_log=calls)
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertIn("Module is loaded", res.stdout)
                self.assertIn(f"{mod}\t16384\t0", res.stdout)
                self.assertEqual(len(calls.read_text(encoding="utf-8").splitlines()), 1)


if __name__ == "__main__":
    unittest.main()
