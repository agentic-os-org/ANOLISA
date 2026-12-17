# SPDX-License-Identifier: Apache-2.0
"""Verify build-kernel.sh install_kernel rejects unknown methods and missing dirs."""

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "devops/kernel-dev/scripts/build-kernel.sh"


class KernelDevBuildKernelInstallTest(unittest.TestCase):
    def _run_install_kernel(self, args: list[str], work_dir: Path) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as bin_tmp:
            bin_dir = Path(bin_tmp)
            # Provide nproc stub for macOS compatibility when sourcing build-kernel.sh
            nproc = bin_dir / "nproc"
            nproc.write_text("#!/bin/sh\necho 2\n", encoding="utf-8")
            nproc.chmod(stat.S_IRWXU)

            quoted_args = " ".join(f'"{a}"' for a in args)
            cmd = (
                f'source "{SCRIPT}"\n'
                f'WORK_DIR="{work_dir}"\n'
                f'LOG_FILE="{work_dir}/build.log"\n'
                f'SUDO_CMD=""\n'
                f"install_kernel {quoted_args}\n"
            )
            env = dict(os.environ, PATH=f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}")
            return subprocess.run(
                ["/bin/bash", "-c", cmd],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )

    def test_unknown_install_method_fails_without_reboot_hint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            res = self._run_install_kernel(["invalid-method"], Path(tmp))
            combined = res.stdout + res.stderr
            self.assertNotEqual(res.returncode, 0, combined)
            self.assertIn("Unknown install method: invalid-method", combined)
            self.assertNotIn("Reboot to use new kernel", combined)

    def test_upstream_install_rejects_missing_source_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            res = self._run_install_kernel(["upstream", "6.12.9"], Path(tmp))
            combined = res.stdout + res.stderr
            self.assertNotEqual(res.returncode, 0, combined)
            self.assertIn("Upstream kernel source directory not found", combined)
            self.assertNotIn("Reboot to use new kernel", combined)


if __name__ == "__main__":
    unittest.main()
