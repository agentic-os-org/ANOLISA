#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for lsmod failure handling in kernel-dev/scripts/test-module.sh."""

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import List, Optional, Tuple

SCRIPT = Path(__file__).resolve().parents[1] / "devops/kernel-dev/scripts/test-module.sh"
ROOT_CHECK = re.compile(r'^if \[ "\$EUID" -ne 0 \]; then[ \t]*$', re.MULTILINE)
POSIX_TOOLS = ("dirname", "grep", "tail", "ls", "cat", "rm")


@unittest.skipIf(os.name == "nt" or shutil.which("bash") is None, "POSIX bash is required")
class TestModuleLsmodFailures(unittest.TestCase):
    def _run(
        self, *, fail_on_call: Optional[int] = None, fail_exit: int = 1,
        preloaded: bool = False, omit_lsmod: bool = False, separator: str = " ",
    ) -> Tuple[subprocess.CompletedProcess, List[str]]:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            bindir, ko_dir = root / "bin", root / "ko"
            bindir.mkdir()
            ko_dir.mkdir()
            unpriv, count = ROOT_CHECK.subn("if false; then", SCRIPT.read_text(encoding="utf-8"))
            self.assertEqual(count, 1)
            test_script = ko_dir / "test-module.sh"
            test_script.write_text(unpriv, encoding="utf-8")
            test_script.chmod(0o755)
            (ko_dir / "hello_module.ko").write_text("stub", encoding="utf-8")
            state, calls, cmds = root / "loaded", root / "lsmod.calls", root / "cmds.log"
            if preloaded:
                state.touch()
            fail_block = (
                f'if [ "$n" -eq {fail_on_call} ]; then echo "lsmod: /proc/modules unreadable" >&2; exit {fail_exit}; fi\n'
                if fail_on_call is not None else ""
            )
            stubs = {
                "modinfo": '#!/bin/sh\necho "filename: $1"\n',
                "insmod": f'#!/bin/sh\necho "insmod" >> "{cmds}"\n: > "{state}"\n',
                "rmmod": f'#!/bin/sh\necho "rmmod" >> "{cmds}"\nrm -f "{state}"\n',
                "dmesg": "#!/bin/sh\nexit 0\n",
                "sleep": "#!/bin/sh\nexit 0\n",
            }
            if not omit_lsmod:
                stubs["lsmod"] = (
                    f'#!/bin/sh\nn=0; [ -f "{calls}" ] && n=$(cat "{calls}")\n'
                    f'n=$((n + 1)); printf "%s" "$n" > "{calls}"\n{fail_block}'
                    f'[ -f "{state}" ] && printf "hello_module{separator}16384{separator}0\\n"\nexit 0\n'
                )
            for name, body in stubs.items():
                p = bindir / name
                p.write_text(body, encoding="utf-8")
                p.chmod(0o755)
            for tool in POSIX_TOOLS:
                real = shutil.which(tool)
                if real and not (bindir / tool).exists():
                    os.symlink(real, bindir / tool)
            proc = subprocess.run(
                [shutil.which("bash"), str(test_script), "hello_module"],
                cwd=root, env={"PATH": str(bindir), "HOME": str(root), "LC_ALL": "C"},
                capture_output=True, text=True, timeout=15,
            )
            return proc, (cmds.read_text(encoding="utf-8").splitlines() if cmds.exists() else [])

    def test_lsmod_failure_in_step2_precheck_aborts_before_insmod(self) -> None:
        proc, cmds = self._run(fail_on_call=1)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("Failed to query loaded modules (lsmod exited with status 1)", proc.stderr)
        self.assertIn("/proc/modules unreadable", proc.stderr)
        self.assertNotIn("Module is not loaded", proc.stdout)
        self.assertEqual(cmds, [])

    def test_lsmod_failure_after_preunload_aborts_before_insmod(self) -> None:
        proc, cmds = self._run(preloaded=True, fail_on_call=2, fail_exit=2)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("Failed to query loaded modules (lsmod exited with status 2)", proc.stderr)
        self.assertNotIn("Module is not loaded", proc.stdout)
        self.assertEqual(cmds, ["rmmod"])

    def test_lsmod_failure_in_step4_load_verify_reports_query_error(self) -> None:
        proc, cmds = self._run(fail_on_call=2)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("Failed to query loaded modules (lsmod exited with status 1)", proc.stderr)
        self.assertNotIn("Module failed to load", proc.stdout)
        # insmod succeeded, so the EXIT trap must unload the module even though
        # the lsmod query that follows it failed.
        self.assertEqual(cmds, ["insmod", "rmmod"])
        self.assertIn("Module was unloaded by the cleanup handler", proc.stderr)

    def test_lsmod_failure_in_step9_unload_verify_does_not_false_pass(self) -> None:
        proc, cmds = self._run(fail_on_call=3)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("Failed to query loaded modules (lsmod exited with status 1)", proc.stderr)
        self.assertNotIn("Module is unloaded", proc.stdout)
        self.assertNotIn("All tests passed", proc.stdout)
        self.assertEqual(cmds, ["insmod", "rmmod"])

    def test_missing_lsmod_binary_aborts_before_insmod(self) -> None:
        proc, cmds = self._run(omit_lsmod=True)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("Failed to query loaded modules", proc.stderr)
        self.assertNotIn("Module is not loaded", proc.stdout)
        self.assertEqual(cmds, [])

    def test_healthy_lsmod_with_tab_separator_passes(self) -> None:
        proc, cmds = self._run(separator="\\t")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("All tests passed", proc.stdout)
        self.assertEqual(cmds, ["insmod", "rmmod"])


if __name__ == "__main__":
    unittest.main()
