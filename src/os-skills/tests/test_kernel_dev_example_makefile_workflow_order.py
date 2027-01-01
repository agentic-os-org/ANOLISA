# SPDX-License-Identifier: Apache-2.0
"""Regression tests for parallel reload/test ordering in kernel-dev example Makefiles."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

EXAMPLES_DIR = (
    Path(__file__).resolve().parents[1] / "devops" / "kernel-dev" / "examples"
)
ALL_MODULES = ("hello_module", "param_module", "char_device", "proc_module")
INTERACTIVE_MODULES = ("char_device", "proc_module")


class KernelDevExampleMakefileWorkflowOrderTests(unittest.TestCase):
    def _run_make(
        self,
        module: str,
        *make_args: str,
        initially_loaded: bool = False,
        extra_env: dict[str, str] | None = None,
    ) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        make_bin = shutil.which("make")
        if make_bin is None:
            self.skipTest("make is not available")
        makefile = EXAMPLES_DIR / module / "Makefile"
        with tempfile.TemporaryDirectory(prefix="kernel-dev-order-") as tmp:
            root = Path(tmp)
            kdir = root / "kdir"
            kdir.mkdir()
            trace = root / "trace.log"
            loaded_flag = root / "loaded"
            if initially_loaded:
                loaded_flag.write_text("1\n", encoding="utf-8")

            # Add slight delay on build and unload steps so parallel races
            # without dependency edges consistently trigger under -j4.
            (kdir / "Makefile").write_text(
                ".PHONY: modules clean\n"
                "modules:\n"
                "\t@sleep 0.15\n"
                f"\t@printf 'modules\\n' >> '{trace}'\n"
                "clean:\n"
                f"\t@printf 'clean\\n' >> '{trace}'\n",
                encoding="utf-8",
            )

            bin_dir = root / "bin"
            bin_dir.mkdir()

            sudo_stub = bin_dir / "sudo"
            sudo_stub.write_text(
                "#!/bin/sh\n"
                'cmd="$1"\n'
                'if [ "$cmd" = "insmod" ]; then\n'
                "  sleep 0.05\n"
                f"  printf 'insmod\\n' >> '{trace}'\n"
                f"  : > '{loaded_flag}'\n"
                'elif [ "$cmd" = "rmmod" ]; then\n'
                "  sleep 0.15\n"
                f"  printf 'rmmod\\n' >> '{trace}'\n"
                f"  rm -f '{loaded_flag}'\n"
                'elif [ "$cmd" = "cat" ] || [ "$cmd" = "tee" ]; then\n'
                "  exit 0\n"
                "fi\n"
                "exit 0\n",
                encoding="utf-8",
            )
            sudo_stub.chmod(0o755)

            lsmod_stub = bin_dir / "lsmod"
            lsmod_stub.write_text(
                "#!/bin/sh\n"
                f"if [ -f '{loaded_flag}' ]; then\n"
                f"  printf '%s 16384 0\\n' '{module}'\n"
                "fi\n"
                "exit 0\n",
                encoding="utf-8",
            )
            lsmod_stub.chmod(0o755)

            dmesg_stub = bin_dir / "dmesg"
            dmesg_stub.write_text(
                "#!/bin/sh\n"
                f"if [ -f '{loaded_flag}' ]; then\n"
                f"  printf 'status:loaded\\n' >> '{trace}'\n"
                "else\n"
                f"  printf 'status:unloaded\\n' >> '{trace}'\n"
                "fi\n"
                "exit 0\n",
                encoding="utf-8",
            )
            dmesg_stub.chmod(0o755)

            cat_stub = bin_dir / "cat"
            cat_stub.write_text(
                "#!/bin/sh\n"
                'case "$1" in\n'
                "  /proc/*|/dev/*) exit 0 ;;\n"
                '  *) exec /bin/cat "$@" ;;\n'
                "esac\n",
                encoding="utf-8",
            )
            cat_stub.chmod(0o755)

            env = {
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                "LC_ALL": "C",
            }
            if extra_env:
                env.update(extra_env)

            result = subprocess.run(
                [make_bin, "-s", "-f", str(makefile), f"KERNEL_DIR={kdir}", *make_args],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            events = (
                trace.read_text(encoding="utf-8").splitlines()
                if trace.exists()
                else []
            )
            return result, events

    def test_parallel_reload_unloads_before_installing(self) -> None:
        for module in ALL_MODULES:
            with self.subTest(module=module):
                result, events = self._run_make(
                    module, "-j4", "reload", initially_loaded=True
                )
                self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
                self.assertEqual(events, ["rmmod", "insmod"])

    def test_parallel_interactive_test_orders_build_install_and_status(self) -> None:
        for module in INTERACTIVE_MODULES:
            with self.subTest(module=module):
                result, events = self._run_make(
                    module, "-j4", "test", initially_loaded=False
                )
                self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
                self.assertEqual(
                    events,
                    ["modules", "insmod", "status:loaded", "status:loaded"],
                )

    def test_interactive_test_propagates_makefile_and_kernel_dir_to_submake(self) -> None:
        for module in INTERACTIVE_MODULES:
            with self.subTest(module=module):
                result, events = self._run_make(
                    module, "test", initially_loaded=False
                )
                self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
                self.assertEqual(
                    events,
                    ["modules", "insmod", "status:loaded", "status:loaded"],
                )

    def test_standalone_install_and_status_remain_independent(self) -> None:
        for module in ALL_MODULES:
            with self.subTest(module=module):
                result, events = self._run_make(
                    module, "install", initially_loaded=False
                )
                self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
                self.assertEqual(events, ["insmod"])


if __name__ == "__main__":
    unittest.main()
