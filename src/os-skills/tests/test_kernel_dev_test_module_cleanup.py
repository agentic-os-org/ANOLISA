#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for module cleanup when kernel-dev/scripts/test-module.sh fails."""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from typing import Dict, List, Tuple

SCRIPT = Path(__file__).resolve().parents[1] / "devops/kernel-dev/scripts/test-module.sh"
ROOT_CHECK = re.compile(r'^if \[ "\$EUID" -ne 0 \]; then[ \t]*$', re.MULTILINE)
POSIX_TOOLS = ("dirname", "grep", "tail", "ls", "cat", "rm")


@unittest.skipIf(os.name == "nt" or shutil.which("bash") is None, "POSIX bash is required")
class TestModuleCleanupOnFailure(unittest.TestCase):
    def _prepare(
        self,
        root: Path,
        *,
        module_name: str = "hello_module",
        insmod_exit: int = 0,
        rmmod_exit: int = 0,
        lsmod_lists_after_insmod: bool = True,
        sleep_seconds: int = 0,
    ) -> Tuple[Path, Path, Path]:
        bindir = root / "bin"
        scripts = root / "scripts"
        bindir.mkdir()
        scripts.mkdir()
        loaded = root / "loaded"
        cmds = root / "cmds.log"
        unpriv, count = ROOT_CHECK.subn("if false; then", SCRIPT.read_text(encoding="utf-8"))
        self.assertEqual(count, 1)
        test_script = scripts / "test-module.sh"
        test_script.write_text(unpriv, encoding="utf-8")
        test_script.chmod(0o755)
        example = root / "examples" / module_name
        example.mkdir(parents=True)
        (example / f"{module_name}.ko").write_text("stub", encoding="utf-8")
        if module_name == "char_device":
            (example / "Makefile").write_text("DEVICE_NAME := chardev\n", encoding="utf-8")
        kernel_name = module_name.replace("-", "_")
        sleep_stub = (
            f"#!/bin/sh\nexec /bin/sleep {sleep_seconds}\n"
            if sleep_seconds
            else "#!/bin/sh\nexit 0\n"
        )
        stubs: Dict[str, str] = {
            "modinfo": '#!/bin/sh\necho "filename: $1"\n',
            "insmod": (
                f'#!/bin/sh\necho "insmod" >> "{cmds}"\n'
                f"[ {insmod_exit} -eq 0 ] || exit {insmod_exit}\n"
                f': > "{loaded}"\n'
            ),
            "rmmod": (
                f'#!/bin/sh\necho "rmmod" >> "{cmds}"\n'
                f"[ {rmmod_exit} -eq 0 ] || exit {rmmod_exit}\n"
                f'rm -f "{loaded}"\n'
            ),
            "dmesg": "#!/bin/sh\nexit 0\n",
            "sleep": sleep_stub,
        }
        if lsmod_lists_after_insmod:
            stubs["lsmod"] = (
                f'#!/bin/sh\n[ -f "{loaded}" ] && '
                f'printf "%s 16384 0 - Live\\n" "{kernel_name}"\nexit 0\n'
            )
        else:
            stubs["lsmod"] = "#!/bin/sh\nexit 0\n"
        for name, body in stubs.items():
            stub = bindir / name
            stub.write_text(body, encoding="utf-8")
            stub.chmod(0o755)
        for tool in POSIX_TOOLS:
            real = shutil.which(tool)
            if real and not (bindir / tool).exists():
                os.symlink(real, bindir / tool)
        return test_script, bindir, cmds

    def _env(self, root: Path, bindir: Path) -> Dict[str, str]:
        return {"PATH": str(bindir), "HOME": str(root), "LC_ALL": "C"}

    def _run(
        self,
        *,
        module_name: str = "hello_module",
        insmod_exit: int = 0,
        rmmod_exit: int = 0,
        lsmod_lists_after_insmod: bool = True,
    ) -> Tuple[subprocess.CompletedProcess, List[str]]:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            test_script, bindir, cmds = self._prepare(
                root,
                module_name=module_name,
                insmod_exit=insmod_exit,
                rmmod_exit=rmmod_exit,
                lsmod_lists_after_insmod=lsmod_lists_after_insmod,
            )
            proc = subprocess.run(
                [shutil.which("bash"), str(test_script), module_name],
                cwd=root,
                env=self._env(root, bindir),
                capture_output=True,
                text=True,
                timeout=30,
            )
            calls = cmds.read_text(encoding="utf-8").splitlines() if cmds.exists() else []
            return proc, calls

    def test_device_check_failure_unloads_module(self) -> None:
        proc, cmds = self._run(module_name="char_device")
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, output)
        self.assertIn("Expected device entry not found", output)
        self.assertEqual(cmds, ["insmod", "rmmod"])
        self.assertIn("Module was unloaded by the cleanup handler", proc.stderr)
        self.assertNotIn("All tests passed", output)

    def test_rmmod_failure_at_step8_reports_still_loaded(self) -> None:
        proc, cmds = self._run(rmmod_exit=1)
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, output)
        self.assertIn("rmmod failed", output)
        self.assertIn("STILL LOADED", output)
        self.assertNotIn("Module unloaded", proc.stdout)
        self.assertNotIn("All tests passed", output)
        self.assertEqual(cmds, ["insmod", "rmmod", "rmmod"])

    def test_failed_insmod_does_not_unload(self) -> None:
        proc, cmds = self._run(insmod_exit=1)
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, output)
        self.assertEqual(cmds, ["insmod"])
        self.assertNotIn("STILL LOADED", output)
        self.assertNotIn("cleanup handler", output)

    def test_step4_missing_module_does_not_claim_still_loaded(self) -> None:
        proc, cmds = self._run(lsmod_lists_after_insmod=False)
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, output)
        self.assertIn("Module failed to load", proc.stdout)
        self.assertEqual(cmds, ["insmod"])
        self.assertNotIn("STILL LOADED", output)
        self.assertNotIn("cleanup handler", output)

    def test_happy_path_unloads_once_without_cleanup_message(self) -> None:
        proc, cmds = self._run()
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, output)
        self.assertEqual(cmds, ["insmod", "rmmod"])
        self.assertNotIn("cleanup handler", output)
        self.assertIn("All tests passed", proc.stdout)

    def test_interrupted_sleep_unloads_module(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            test_script, bindir, cmds = self._prepare(root, sleep_seconds=30)
            proc = subprocess.Popen(
                [shutil.which("bash"), str(test_script), "hello_module"],
                cwd=root,
                env=self._env(root, bindir),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            try:
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    if cmds.exists() and "insmod" in cmds.read_text(encoding="utf-8"):
                        break
                    time.sleep(0.05)
                time.sleep(0.3)
                os.killpg(proc.pid, signal.SIGTERM)
                stdout, stderr = proc.communicate(timeout=15)
            finally:
                if proc.poll() is None:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.communicate()
            output = stdout + stderr
            self.assertEqual(proc.returncode, 143, output)
            self.assertEqual(cmds.read_text(encoding="utf-8").splitlines(), ["insmod", "rmmod"])
            self.assertIn("Module was unloaded by the cleanup handler", stderr)
            self.assertNotIn("All tests passed", stdout)


if __name__ == "__main__":
    unittest.main()
