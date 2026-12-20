#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for bounded dmesg module filtering in kernel-dev/scripts/test-module.sh."""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import List, Optional, Tuple

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "devops" / "kernel-dev" / "scripts" / "test-module.sh"
ROOT_CHECK = re.compile(r'^if \[ "\$EUID" -ne 0 \]; then[ \t]*$', re.MULTILINE)


def _step_section(stdout: str, header: str, next_header: str) -> str:
    start = stdout.find(header)
    end = stdout.find(next_header, start) if start != -1 else -1
    if start == -1 or end == -1:
        raise AssertionError(f"missing section {header!r}..{next_header!r} in:\n{stdout}")
    return stdout[start:end]


@unittest.skipIf(shutil.which("bash") is None, "bash is required")
class TestModuleDmesgFilter(unittest.TestCase):
    def _run(self, dmesg_lines: List[str], *, module_name: str = "hello_module", unload_dmesg_lines: Optional[List[str]] = None, dmesg_exit_code: int = 0) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            bindir, ko_dir = root / "bin", root / "ko"
            bindir.mkdir()
            ko_dir.mkdir()
            unprivileged, count = ROOT_CHECK.subn("if false; then", SCRIPT.read_text(encoding="utf-8"))
            self.assertEqual(count, 1, "root check not found in test-module.sh")
            test_script = ko_dir / "test-module.sh"
            test_script.write_text(unprivileged, encoding="utf-8")
            test_script.chmod(0o755)
            if "/" not in module_name and module_name not in (".", ".."):
                (ko_dir / f"{module_name}.ko").write_text("stub", encoding="utf-8")
            dmesg_file, unload_file, state_file = root / "dmesg.txt", root / "dmesg_unload.txt", root / "loaded"
            dmesg_file.write_text(("\n".join(dmesg_lines) + "\n") if dmesg_lines else "", encoding="utf-8")
            if unload_dmesg_lines:
                unload_file.write_text("\n".join(unload_dmesg_lines) + "\n", encoding="utf-8")
            kmod = module_name.replace("-", "_")
            for name, body in (("modinfo", '#!/bin/sh\necho "filename: $1"\n'), ("lsmod", f'#!/bin/sh\n[ -f "{state_file}" ] && echo "{kmod} 16384 0"\nexit 0\n'), ("insmod", f'#!/bin/sh\n: > "{state_file}"\n'), ("rmmod", f'#!/bin/sh\nrm -f "{state_file}"\n[ -f "{unload_file}" ] && cat "{unload_file}" >> "{dmesg_file}"\nexit 0\n'), ("sleep", "#!/bin/sh\nexit 0\n"), ("dmesg", f'#!/bin/sh\ncat "{dmesg_file}"\nexit {dmesg_exit_code}\n')):
                (bindir / name).write_text(body, encoding="utf-8")
                (bindir / name).chmod(0o755)
            env = dict(os.environ, PATH=f"{bindir}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}", LC_ALL="C")
            return subprocess.run(["bash", str(test_script), module_name], cwd=root, env=env, capture_output=True, text=True, timeout=15)

    def _sections(self, stdout: str) -> Tuple[str, str]:
        return _step_section(stdout, "Step 6: Kernel Logs (dmesg)", "Step 7: Test Duration"), _step_section(stdout, "Step 10: Final Kernel Logs", "Test Complete!")

    def test_module_logs_before_unrelated_dmesg_burst_are_preserved(self) -> None:
        lines = [f"[  10.{i:03d}] hello_module: initialized cleanly ({i})" for i in range(3)] + [f"[  20.{i:03d}] usb 1-1: unrelated kernel chatter burst line {i}" for i in range(25)]
        res = self._run(lines)
        self.assertEqual(res.returncode, 0, res.stderr)
        for sec in self._sections(res.stdout):
            self.assertIn("hello_module: initialized cleanly (0)", sec)
            self.assertIn("hello_module: initialized cleanly (2)", sec)
            self.assertNotIn("No logs found", sec)
            self.assertNotIn("unrelated kernel chatter", sec)

    def test_step6_caps_at_ten_and_step10_caps_at_five_matching_lines(self) -> None:
        lines = [line for idx in range(1, 15) for line in (f"[  10.{idx:03d}] hello_module: diagnostic entry-{idx:02d}", f"[  10.{idx:03d}] eth0: unrelated packet burst-{idx:02d}")]
        res = self._run(lines)
        self.assertEqual(res.returncode, 0, res.stderr)
        step6, step10 = self._sections(res.stdout)
        self.assertNotIn("entry-04", step6)
        self.assertIn("entry-05", step6)
        self.assertIn("entry-14", step6)
        self.assertNotIn("entry-09", step10)
        self.assertIn("entry-10", step10)
        self.assertIn("entry-14", step10)

    def test_dynamic_unload_logs_survive_post_rmmod_kernel_burst(self) -> None:
        init_lines = ["[  11.001] hello_module: module init succeeded"] + [f"[  12.{i:03d}] audit: unrelated init burst {i}" for i in range(15)]
        unload_lines = ["[  15.001] hello_module: module exit succeeded"] + [f"[  16.{i:03d}] audit: unrelated unload burst {i}" for i in range(15)]
        res = self._run(init_lines, unload_dmesg_lines=unload_lines)
        self.assertEqual(res.returncode, 0, res.stderr)
        step6, step10 = self._sections(res.stdout)
        self.assertIn("module init succeeded", step6)
        self.assertNotIn("module exit succeeded", step6)
        self.assertIn("module init succeeded", step10)
        self.assertIn("module exit succeeded", step10)

    def test_prefix_suffix_and_hyphen_counterexamples_are_excluded(self) -> None:
        noise = ["[  30.001] hello_module2: numeric suffix noise", "[  30.002] hello_module-extra: hyphen suffix noise", "[  30.003] hello_module_v2: underscore suffix noise", "[  30.004] other-hello_module: hyphen prefix noise", "[  30.005] other_hello_module: underscore prefix noise", "[  30.006] xhello_module: alpha prefix noise"]
        res = self._run(noise, module_name="hello_module")
        self.assertEqual(res.returncode, 0, res.stderr)
        for sec in self._sections(res.stdout):
            self.assertIn("No logs found", sec)
            self.assertNotIn("noise", sec)

    def test_hyphenated_module_matches_raw_and_normalized_tokens_case_insensitively(self) -> None:
        lines = ["[  40.001] my-mod-v2: unrelated hyphen neighbor", "[  40.002] my_mod2: unrelated numeric neighbor", "[  40.003] prefix_my_mod: unrelated prefix neighbor", "[  40.004] my_mod: normalized lowercase init", "[  40.005] MY-MOD: uppercase dashed diagnostic"] + [f"[  41.{i:03d}] usb: unrelated kernel chatter {i}" for i in range(15)]
        res = self._run(lines, module_name="my-mod")
        self.assertEqual(res.returncode, 0, res.stderr)
        step6, _ = self._sections(res.stdout)
        self.assertIn("my_mod: normalized lowercase init", step6)
        self.assertIn("MY-MOD: uppercase dashed diagnostic", step6)
        for excluded in ("my-mod-v2", "my_mod2", "prefix_my_mod"):
            self.assertNotIn(excluded, step6)

    def test_empty_or_failing_dmesg_and_invalid_names_behave_safely(self) -> None:
        for exit_code in (0, 1):
            with self.subTest(dmesg_exit_code=exit_code):
                res = self._run([], dmesg_exit_code=exit_code)
                self.assertEqual(res.returncode, 0, res.stderr)
                for sec in self._sections(res.stdout):
                    self.assertIn("No logs found", sec)
        for bad_name in ("foo.bar", "mod*name", "bad[0]"):
            with self.subTest(module_name=bad_name):
                res = self._run(["fooXbar: unrelated dot match"], module_name=bad_name)
                self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
                self.assertIn("Invalid module name", res.stderr)


if __name__ == "__main__":
    unittest.main()
