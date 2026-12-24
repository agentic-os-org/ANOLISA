#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for install_kernel() method and artifact validation."""

import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Dict, List, Tuple

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "devops/kernel-dev/scripts/build-kernel.sh"


def _write_exe(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


@unittest.skipUnless(os.name == "posix", "POSIX bash is required")
class TestKernelDevInstallKernelMethod(unittest.TestCase):
    def _prepare(self, root: Path, arch: str = "x86_64") -> Tuple[Path, Path, Path, Path, Path]:
        fake_bin = root / "bin"
        fake_bin.mkdir()
        call_log = root / "calls.log"
        call_log.write_text("", encoding="utf-8")
        out_dir = root / "rpmbuild dir"
        work_dir = root / "upstream dir"

        _write_exe(fake_bin / "uname", f'#!/bin/sh\ncase "$1" in\n  -m) echo {arch} ;;\n  -r) echo 6.6.0-fake ;;\nesac\n')
        _write_exe(fake_bin / "nproc", "#!/bin/sh\necho 4\n")
        _write_exe(fake_bin / "sudo", '#!/bin/sh\nexec "$@"\n')
        _write_exe(fake_bin / "rpm", f'#!/bin/sh\nfor a in "$@"; do printf "rpm:%s\\n" "$a" >> "{call_log}"; done\n')
        _write_exe(fake_bin / "make", f'#!/bin/sh\necho "make:$*" >> "{call_log}"\n')
        _write_exe(fake_bin / "grub2-mkconfig", f'#!/bin/sh\necho "grub2:$*" >> "{call_log}"\n')

        os_release = root / "os-release"
        os_release.write_text('ID="alinux"\n', encoding="utf-8")
        patched = root / "build-kernel.sh"
        text = (
            SCRIPT.read_text(encoding="utf-8")
            .replace("/etc/os-release", str(os_release))
            .replace('OUTPUT_DIR="/root/rpmbuild"', f'OUTPUT_DIR="{out_dir}"')
            .replace('WORK_DIR="/root/upstream-kernel"', f'WORK_DIR="{work_dir}"')
            .replace('LOG_FILE="/root/kernel-build.log"', f'LOG_FILE="{root}/kernel-build.log"')
        )
        _write_exe(patched, text)
        shutil.copy(SCRIPT.with_name("packages.sh"), root)
        return patched, fake_bin, call_log, out_dir, work_dir

    def _run(self, args: List[str], fake_bin: Path) -> subprocess.CompletedProcess:
        env: Dict[str, str] = os.environ.copy()
        env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
        return subprocess.run(args, capture_output=True, text=True, env=env, timeout=30)

    def test_cli_unknown_install_method_fails_with_usage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            patched, fake_bin, call_log, _, _ = self._prepare(Path(tmp))
            proc = self._run(["bash", str(patched), "install", "bogus"], fake_bin)
            output = proc.stdout + proc.stderr
            self.assertEqual(proc.returncode, 1, output)
            self.assertIn("Unknown install method: bogus", output)
            self.assertIn("Usage:", proc.stdout)
            self.assertNotIn("Reboot to use new kernel", output)
            self.assertEqual(call_log.read_text(encoding="utf-8"), "")

    def test_direct_empty_and_unknown_method_fail_with_usage(self) -> None:
        for method in ("", "tarball"):
            with self.subTest(method=method), tempfile.TemporaryDirectory() as tmp:
                patched, fake_bin, call_log, _, _ = self._prepare(Path(tmp))
                cmd = (
                    f'set -eo pipefail; source "{patched}"; SUDO_CMD=""; ARCH="x86_64"; '
                    f'install_kernel "{method}"'
                )
                proc = self._run(["bash", "-c", cmd], fake_bin)
                output = proc.stdout + proc.stderr
                self.assertEqual(proc.returncode, 1, output)
                self.assertIn(f"Unknown install method: {method}", output)
                self.assertIn("Usage:", proc.stdout)
                self.assertNotIn("Reboot to use new kernel", output)
                self.assertEqual(call_log.read_text(encoding="utf-8"), "")

    def test_install_srpm_fails_when_rpm_dir_missing_or_empty(self) -> None:
        for setup_mode in ("missing_dir", "empty_dir", "non_kernel_rpm"):
            with self.subTest(mode=setup_mode), tempfile.TemporaryDirectory() as tmp:
                patched, fake_bin, call_log, out_dir, _ = self._prepare(Path(tmp))
                rpm_dir = out_dir / "RPMS" / "x86_64"
                if setup_mode in ("empty_dir", "non_kernel_rpm"):
                    rpm_dir.mkdir(parents=True)
                if setup_mode == "non_kernel_rpm":
                    (rpm_dir / "perf-6.6.0.x86_64.rpm").write_text("other", encoding="utf-8")

                proc = self._run(["bash", str(patched), "install", "srpm"], fake_bin)
                output = proc.stdout + proc.stderr
                self.assertEqual(proc.returncode, 1, output)
                self.assertIn(f"No kernel RPM packages found in {rpm_dir}/", output)
                self.assertNotIn("SRPM kernel installed", output)
                self.assertNotIn("Reboot to use new kernel", output)
                self.assertEqual(call_log.read_text(encoding="utf-8"), "")

    def test_install_srpm_ignores_non_file_matches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            patched, fake_bin, call_log, out_dir, _ = self._prepare(Path(tmp))
            rpm_dir = out_dir / "RPMS" / "x86_64"
            (rpm_dir / "kernel-stage.rpm").mkdir(parents=True)
            (rpm_dir / "kernel-missing.rpm").symlink_to("missing")
            proc = self._run(["bash", str(patched), "install", "srpm"], fake_bin)
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("No kernel RPM packages found", proc.stdout + proc.stderr)
            self.assertEqual(call_log.read_text(encoding="utf-8"), "")

    def test_install_srpm_passes_multiple_rpms_safely_and_skips_unrelated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            patched, fake_bin, call_log, out_dir, _ = self._prepare(Path(tmp))
            rpm_dir = out_dir / "RPMS" / "x86_64"
            rpm_dir.mkdir(parents=True)
            rpm_core = rpm_dir / "kernel-core-6.6.0.x86_64.rpm"
            rpm_devel = rpm_dir / "kernel-devel-6.6.0.x86_64.rpm"
            unrelated = rpm_dir / "other-6.6.0.x86_64.rpm"
            (rpm_dir / "kernel-staging.rpm").mkdir()
            for item in (rpm_core, rpm_devel, unrelated):
                item.write_text("rpm", encoding="utf-8")

            proc = self._run(["bash", str(patched), "install", "srpm"], fake_bin)
            output = proc.stdout + proc.stderr
            self.assertEqual(proc.returncode, 0, output)
            self.assertEqual(
                call_log.read_text(encoding="utf-8").splitlines(),
                ["rpm:-ivh", f"rpm:{rpm_core}", f"rpm:{rpm_devel}", "grub2:-o /boot/grub2/grub.cfg"],
            )
            self.assertIn("SRPM kernel installed", output)

    def test_install_srpm_restores_prior_nullglob_state(self) -> None:
        for prior_flag, expected in (("-u", "NULLGLOB=off"), ("-s", "NULLGLOB=on")):
            with self.subTest(prior_flag=prior_flag), tempfile.TemporaryDirectory() as tmp:
                patched, fake_bin, call_log, out_dir, _ = self._prepare(Path(tmp))
                rpm_dir = out_dir / "RPMS" / "x86_64"
                rpm_dir.mkdir(parents=True)
                pkg = rpm_dir / "kernel-6.6.0.x86_64.rpm"
                pkg.write_text("rpm", encoding="utf-8")
                cmd = (
                    f'set -eo pipefail; source "{patched}"; SUDO_CMD=""; ARCH="x86_64"; '
                    f'shopt {prior_flag} nullglob; install_kernel "srpm"; '
                    'if shopt -q nullglob; then echo "NULLGLOB=on"; else echo "NULLGLOB=off"; fi'
                )
                proc = self._run(["bash", "-c", cmd], fake_bin)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn(expected, proc.stdout.splitlines())
                self.assertIn(f"rpm:{pkg}", call_log.read_text(encoding="utf-8"))

    def test_install_upstream_fails_when_source_dir_missing_or_not_directory(self) -> None:
        for mode in ("missing", "regular_file"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                patched, fake_bin, call_log, _, work_dir = self._prepare(Path(tmp))
                src_dir = work_dir / "linux-6.14.2"
                if mode == "regular_file":
                    work_dir.mkdir(parents=True)
                    src_dir.write_text("not a dir", encoding="utf-8")

                proc = self._run(["bash", str(patched), "install", "upstream", "6.14.2"], fake_bin)
                output = proc.stdout + proc.stderr
                self.assertEqual(proc.returncode, 1, output)
                self.assertIn(f"Kernel source directory not found: {src_dir}", output)
                self.assertNotIn("Upstream kernel installed", output)
                self.assertNotIn("Reboot to use new kernel", output)
                self.assertEqual(call_log.read_text(encoding="utf-8"), "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
