# SPDX-License-Identifier: Apache-2.0
"""Verify kernel-dev example Makefiles execute post-unload status in order."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

EXAMPLES_DIR = Path(__file__).resolve().parents[1] / "devops/kernel-dev/examples"

WORKFLOWS = (
    ("hello_module", "test", ["modules", "insmod", "status:loaded", "rmmod", "status:unloaded"]),
    ("param_module", "test", ["modules", "insmod", "status:loaded", "rmmod", "status:unloaded"]),
    ("char_device", "unload-test", ["status:loaded", "rmmod", "status:unloaded"]),
    ("proc_module", "unload-test", ["status:loaded", "rmmod", "status:unloaded"]),
)


class KernelDevExampleMakefilesTest(unittest.TestCase):
    def run_makefile_raw(
        self,
        module: str,
        *make_args: str,
        initially_loaded: bool = False,
        rmmod_rc: int = 0,
    ) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        make_bin = shutil.which("make")
        if make_bin is None:
            self.skipTest("make is not available")
        makefile = EXAMPLES_DIR / module / "Makefile"
        with tempfile.TemporaryDirectory(prefix="kernel-dev-mk-") as tmp:
            root = Path(tmp)
            kdir = root / "kdir"
            kdir.mkdir()
            trace = root / "trace.log"
            loaded_flag = root / "loaded"
            if initially_loaded:
                loaded_flag.write_text("1\n", encoding="utf-8")

            (kdir / "Makefile").write_text(
                f".PHONY: modules clean\n"
                f"modules:\n"
                f"\t@printf 'modules\\n' >> '{trace}'\n"
                f"clean:\n"
                f"\t@printf 'clean\\n' >> '{trace}'\n",
                encoding="utf-8",
            )

            bin_dir = root / "bin"
            bin_dir.mkdir()

            sudo_stub = bin_dir / "sudo"
            sudo_stub.write_text(
                "#!/bin/sh\n"
                'cmd="$1"\n'
                f'if [ "$cmd" = "insmod" ]; then\n'
                f"  printf 'insmod\\n' >> '{trace}'\n"
                f"  : > '{loaded_flag}'\n"
                f'elif [ "$cmd" = "rmmod" ]; then\n'
                f"  printf 'rmmod\\n' >> '{trace}'\n"
                f"  if [ {rmmod_rc} -eq 0 ]; then\n"
                f"    rm -f '{loaded_flag}'\n"
                f"  fi\n"
                f"  exit {rmmod_rc}\n"
                f"fi\n"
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

            env = {
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                "LC_ALL": "C",
            }
            result = subprocess.run(
                [make_bin, "-s", "-f", str(makefile), f"KERNEL_DIR={kdir}", *make_args],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            if not trace.exists():
                return result, []
            return result, trace.read_text(encoding="utf-8").splitlines()

    def run_makefile(
        self,
        module: str,
        *make_args: str,
        initially_loaded: bool = False,
    ) -> list[str]:
        result, trace = self.run_makefile_raw(
            module, *make_args, initially_loaded=initially_loaded
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        return trace

    def test_serial_workflows_run_post_unload_status(self) -> None:
        for module, target, expected in WORKFLOWS:
            with self.subTest(module=module, target=target):
                got = self.run_makefile(
                    module,
                    target,
                    initially_loaded=(target == "unload-test"),
                )
                self.assertEqual(got, expected)

    def test_parallel_workflows_preserve_step_order(self) -> None:
        for module, target, expected in WORKFLOWS:
            with self.subTest(module=module, target=target):
                got = self.run_makefile(
                    module,
                    "-j4",
                    target,
                    initially_loaded=(target == "unload-test"),
                )
                self.assertEqual(got, expected)

    def test_standalone_targets_remain_independent(self) -> None:
        for module, _, _ in WORKFLOWS:
            with self.subTest(module=module):
                self.assertEqual(self.run_makefile(module, "unload", initially_loaded=True), ["rmmod"])
                self.assertEqual(self.run_makefile(module, "status", initially_loaded=True), ["status:loaded"])
                self.assertEqual(self.run_makefile(module, "status", initially_loaded=False), ["status:unloaded"])

    def test_workflows_fail_when_rmmod_fails_and_module_stays_loaded(self) -> None:
        for module, target, _ in WORKFLOWS:
            with self.subTest(module=module, target=target):
                result, trace = self.run_makefile_raw(
                    module,
                    target,
                    initially_loaded=(target == "unload-test"),
                    rmmod_rc=1,
                )
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("Module is loaded", result.stdout)
                self.assertIn("still loaded after unload", result.stderr)
                self.assertEqual(trace[-1], "rmmod")

    def test_standalone_status_after_unload_fails_when_loaded(self) -> None:
        for module, _, _ in WORKFLOWS:
            with self.subTest(module=module):
                result, trace = self.run_makefile_raw(
                    module,
                    "status-after-unload",
                    initially_loaded=True,
                )
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("Module is loaded", result.stdout)
                self.assertIn("still loaded after unload", result.stderr)
                self.assertEqual(trace, [])

    def test_standalone_status_after_unload_succeeds_when_unloaded(self) -> None:
        for module, _, _ in WORKFLOWS:
            with self.subTest(module=module):
                result, trace = self.run_makefile_raw(
                    module,
                    "status-after-unload",
                    initially_loaded=False,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("Module is not loaded", result.stdout)
                self.assertEqual(trace, ["status:unloaded"])

    def test_unload_stays_idempotent_when_rmmod_fails(self) -> None:
        for module, _, _ in WORKFLOWS:
            with self.subTest(module=module):
                result, trace = self.run_makefile_raw(
                    module,
                    "unload",
                    initially_loaded=True,
                    rmmod_rc=1,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(trace, ["rmmod"])


if __name__ == "__main__":
    unittest.main()
