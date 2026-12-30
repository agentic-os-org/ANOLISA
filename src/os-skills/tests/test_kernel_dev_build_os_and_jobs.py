#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for build-kernel.sh OS release fallback and PARALLEL_JOBS validation."""

import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Dict, Optional, Sequence, Tuple

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "devops" / "kernel-dev" / "scripts" / "build-kernel.sh"


def _write_executable(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _build_stub_environment(
    root: Path, *, arch: str = "x86_64", yum_exit: int = 0, os_release_file: Optional[Path] = None
) -> Tuple[Dict[str, str], Path]:
    fake_bin = root / "bin"
    fake_bin.mkdir(exist_ok=True)
    call_log = root / "calls.log"
    call_log.write_text("", encoding="utf-8")

    _write_executable(
        fake_bin / "uname",
        f'#!/bin/sh\ncase "$1" in\n-m) echo {arch} ;;\n-r) echo 6.6.102-test ;;\nesac\n',
    )
    _write_executable(fake_bin / "nproc", "#!/bin/sh\necho 4\n")
    _write_executable(fake_bin / "sudo", '#!/bin/sh\nexec "$@"\n')
    _write_executable(fake_bin / "yum", f'#!/bin/sh\necho "yum $*" >> "{call_log}"\nexit {yum_exit}\n')
    for tool in ("wget", "yumdownloader", "rpmbuild", "make"):
        _write_executable(fake_bin / tool, f'#!/bin/sh\necho "{tool} $*" >> "{call_log}"\nexit 1\n')

    env = os.environ.copy()
    for tool in ("bash", "dirname", "grep", "cut", "tr", "cat", "ps", "head", "tail"):
        if not (fake_bin / tool).exists():
            (fake_bin / tool).symlink_to(shutil.which(tool))
    env["PATH"] = str(fake_bin)
    env["LC_ALL"] = "C"
    if os_release_file is not None:
        env["OS_RELEASE_FILE"] = str(os_release_file)
    else:
        env.pop("OS_RELEASE_FILE", None)
    return env, call_log


def _run_bash(args: Sequence[str], env: Dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", *args], capture_output=True, text=True, stdin=subprocess.DEVNULL, env=env, check=False
    )


class TestBuildKernelOsReleaseAndParallelJobs(unittest.TestCase):
    def test_detect_system_falls_back_to_unknown_when_os_release_missing_or_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing_file = root / "does-not-exist-os-release"
            dir_path = root / "os-release-dir"
            dir_path.mkdir()
            for candidate in (missing_file, dir_path):
                with self.subTest(os_release=candidate.name):
                    env, _ = _build_stub_environment(root, os_release_file=candidate)
                    proc = _run_bash([str(SCRIPT), "status"], env)
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    self.assertIn("OS: unknown", proc.stdout)
                    self.assertIn("System detected: x86_64 (unknown)", proc.stdout)

    def test_detect_system_handles_missing_id_blank_id_and_quoted_id_values(self) -> None:
        cases = [
            ("missing_id", 'NAME="Alibaba Cloud Linux"\nVERSION_ID="4"\n', "unknown"),
            ("empty_double_quoted_id", 'ID=""\nNAME="Alinux"\n', "unknown"),
            ("whitespace_only_id", "ID=   \nVERSION_ID=4\n", "unknown"),
            ("single_quoted_crlf_id", "ID='alinux'\r\nID_LIKE=\"rhel fedora\"\r\n", "alinux"),
            ("lowercase_key_id", 'id="ubuntu"\nVERSION_ID="24.04"\n', "ubuntu"),
            ("last_id", "ID=debian\r\n  ID='ubuntu'  \r\n", "ubuntu"),
            ("mixed_case_override", 'ID=old\nId="alinux"', "alinux"),
            ("cleared_id", "ID=debian\nID=", "unknown"),
            ("ignore_similar_keys", "ID=ubuntu\nID_LIKE=debian\n", "ubuntu"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for label, content, expected_id in cases:
                with self.subTest(case=label):
                    os_rel = root / f"os-release-{label}"
                    os_rel.write_bytes(content.encode("utf-8"))
                    env, _ = _build_stub_environment(root, os_release_file=os_rel)
                    proc = _run_bash([str(SCRIPT), "status"], env)
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    self.assertIn(f"OS: {expected_id}", proc.stdout)
                    self.assertIn(f"System detected: x86_64 ({expected_id})", proc.stdout)

    def test_cli_rejects_invalid_parallel_jobs_before_install_deps_for_both_build_methods(self) -> None:
        invalid_jobs = ("0", "00", "08", "-1", "-4", "+4", "abc", "1.5", "4cores", "4;id")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            os_rel = root / "os-release"
            os_rel.write_text('ID="alinux"\n', encoding="utf-8")
            for method in ("upstream", "srpm"):
                for bad_jobs in invalid_jobs:
                    with self.subTest(method=method, jobs=bad_jobs):
                        env, call_log = _build_stub_environment(root, os_release_file=os_rel)
                        proc = _run_bash([str(SCRIPT), method, "6.12.9", bad_jobs], env)
                        combined = proc.stdout + proc.stderr
                        self.assertEqual(proc.returncode, 1, combined)
                        self.assertIn("Invalid parallel jobs", combined)
                        self.assertIn("must be a positive integer", combined)
                        self.assertEqual(call_log.read_text(encoding="utf-8"), "")

    def test_sourced_build_functions_reject_invalid_parallel_jobs_before_side_effects(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            os_rel = root / "os-release"
            os_rel.write_text('ID="alinux"\n', encoding="utf-8")
            env, call_log = _build_stub_environment(root, os_release_file=os_rel)
            for func_name in ("build_srpm", "build_upstream"):
                for idx, bad_jobs in enumerate(("", "0", "-2", "8x")):
                    with self.subTest(func=func_name, jobs=bad_jobs):
                        out_dir = root / f"out-{func_name}-{idx}"
                        work_dir = root / f"work-{func_name}-{idx}"
                        cmd = (
                            f'set -eo pipefail; source "{SCRIPT}"; OUTPUT_DIR="{out_dir}"; '
                            f'WORK_DIR="{work_dir}"; LOG_FILE="{root}/kernel-build.log"; '
                            f'KERNEL_VERSION="6.12.9"; PARALLEL_JOBS="{bad_jobs}"; {func_name}'
                        )
                        proc = _run_bash(["-c", cmd], env)
                        combined = proc.stdout + proc.stderr
                        self.assertEqual(proc.returncode, 1, combined)
                        self.assertIn("Invalid parallel jobs", combined)
                        self.assertFalse(out_dir.exists())
                        self.assertFalse(work_dir.exists())
                        self.assertEqual(call_log.read_text(encoding="utf-8"), "")

    def test_valid_parallel_jobs_pass_and_help_or_invalid_method_remain_clean(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing_os_rel = root / "missing-os-release"
            env, call_log = _build_stub_environment(root, yum_exit=1, os_release_file=missing_os_rel)
            for valid_jobs in ("1", "4", "16", "128"):
                with self.subTest(valid_jobs=valid_jobs):
                    proc = _run_bash(
                        ["-c", f'set -eo pipefail; source "{SCRIPT}"; validate_parallel_jobs "{valid_jobs}"'], env
                    )
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

            proc_cli = _run_bash([str(SCRIPT), "upstream", "6.12.9", "8"], env)
            self.assertEqual(proc_cli.returncode, 1, proc_cli.stdout + proc_cli.stderr)
            self.assertIn("OS: unknown", proc_cli.stdout)
            self.assertIn("Failed to install required build dependencies", proc_cli.stdout)
            self.assertIn("yum install -y", call_log.read_text(encoding="utf-8"))

            proc_help = _run_bash([str(SCRIPT), "--help"], env)
            self.assertEqual(proc_help.returncode, 0, proc_help.stdout + proc_help.stderr)
            self.assertIn("positive integer", proc_help.stdout)

            proc_bad_method = _run_bash([str(SCRIPT), "bogus-method", "6.12.9", "not-a-number"], env)
            self.assertEqual(proc_bad_method.returncode, 1, proc_bad_method.stdout + proc_bad_method.stderr)
            self.assertIn("Unknown method: bogus-method", proc_bad_method.stdout)
            self.assertNotIn("Invalid parallel jobs", proc_bad_method.stdout + proc_bad_method.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
