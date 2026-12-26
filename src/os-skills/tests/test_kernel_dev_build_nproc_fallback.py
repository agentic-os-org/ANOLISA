#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for build-kernel.sh default parallel jobs detection when nproc fails."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "devops" / "kernel-dev" / "scripts" / "build-kernel.sh"


def _write_exe(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8", newline="\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _prepare_env(
    root: Path, *, nproc_body: str | None = None, getconf_body: str | None = None
) -> dict[str, str]:
    fake_bin = root / "bin"
    fake_bin.mkdir(exist_ok=True)
    for tool in ("bash", "dirname", "grep", "cut", "tr", "cat", "ps", "head", "tail", "tee"):
        src = shutil.which(tool)
        if src and not (fake_bin / tool).exists():
            (fake_bin / tool).symlink_to(src)
    _write_exe(fake_bin / "uname", '#!/bin/sh\ncase "$1" in\n-m) echo x86_64 ;;\n-r) echo 6.6.102-test ;;\nesac\n')
    _write_exe(fake_bin / "sudo", '#!/bin/sh\nexec "$@"\n')
    if nproc_body is not None:
        _write_exe(fake_bin / "nproc", nproc_body)
    if getconf_body is not None:
        _write_exe(fake_bin / "getconf", getconf_body)
    os_release = root / "os-release"
    os_release.write_text('ID="alinux"\n', encoding="utf-8", newline="\n")
    return {"PATH": str(fake_bin), "LC_ALL": "C", "OS_RELEASE_FILE": str(os_release)}


@unittest.skipUnless(os.name == "posix", "POSIX bash is required")
class TestBuildKernelNprocFallback(unittest.TestCase):
    def _run(self, args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", *args], capture_output=True, text=True, stdin=subprocess.DEVNULL, env=env, timeout=30
        )

    def test_help_and_status_succeed_without_nproc_or_getconf(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = _prepare_env(Path(tmp))
            help_res = self._run([str(SCRIPT), "--help"], env)
            self.assertEqual(help_res.returncode, 0, help_res.stdout + help_res.stderr)
            self.assertIn("Usage:", help_res.stdout)

            status_res = self._run([str(SCRIPT), "status"], env)
            self.assertEqual(status_res.returncode, 0, status_res.stdout + status_res.stderr)
            self.assertIn("System detected: x86_64 (alinux)", status_res.stdout)

    def test_default_jobs_falls_back_to_getconf_when_nproc_missing_fails_or_invalid(self) -> None:
        cases = (
            ("missing", None),
            ("exit_nonzero", "#!/bin/sh\nexit 1\n"),
            ("stdout_then_fail", "#!/bin/sh\necho 16\nexit 1\n"),
            ("zero", "#!/bin/sh\necho 0\n"),
            ("non_numeric", "#!/bin/sh\necho bogus\n"),
            ("multiline", "#!/bin/sh\nprintf '8\\nwarning\\n'\n"),
        )
        getconf = '#!/bin/sh\n[ "$1" = "_NPROCESSORS_ONLN" ] && echo 6\n'
        for label, nproc_body in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                env = _prepare_env(Path(tmp), nproc_body=nproc_body, getconf_body=getconf)
                res = self._run(["-c", f'set -eo pipefail; source "{SCRIPT}"; printf "%s\\n" "$PARALLEL_JOBS"'], env)
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertEqual(res.stdout, "6\n")

    def test_default_jobs_falls_back_to_one_when_both_probes_unavailable_or_invalid(self) -> None:
        cases = (
            ("both_missing", None, None),
            ("both_fail", "#!/bin/sh\nexit 1\n", "#!/bin/sh\nexit 1\n"),
            ("getconf_stdout_then_fail", None, "#!/bin/sh\necho 12\nexit 1\n"),
            ("getconf_undefined", "#!/bin/sh\necho 0\n", "#!/bin/sh\necho undefined\n"),
        )
        for label, nproc_body, getconf_body in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                env = _prepare_env(Path(tmp), nproc_body=nproc_body, getconf_body=getconf_body)
                res = self._run(["-c", f'set -eo pipefail; source "{SCRIPT}"; printf "%s\\n" "$PARALLEL_JOBS"'], env)
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertEqual(res.stdout, "1\n")

    def test_valid_nproc_used_and_explicit_jobs_skips_probes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            marker = root / "probed"
            env = _prepare_env(
                root,
                nproc_body=f'#!/bin/sh\necho nproc >> "{marker}"\nprintf "8\\r\\n"\n',
                getconf_body=f'#!/bin/sh\necho getconf >> "{marker}"\necho 6\n',
            )
            auto_cmd = f'set -eo pipefail; source "{SCRIPT}"; validate_parallel_jobs; printf "%s\\n" "$PARALLEL_JOBS"'
            auto_res = self._run(["-c", auto_cmd], env)
            self.assertEqual(auto_res.returncode, 0, auto_res.stdout + auto_res.stderr)
            self.assertEqual(auto_res.stdout, "8\n")
            self.assertEqual(marker.read_text(encoding="utf-8").splitlines(), ["nproc"])

            marker.unlink()
            exp_cmd = f'set -eo pipefail; source "{SCRIPT}" upstream 6.12.9 4; printf "%s\\n" "$PARALLEL_JOBS"'
            explicit_res = self._run(["-c", exp_cmd], env)
            self.assertEqual(explicit_res.returncode, 0, explicit_res.stdout + explicit_res.stderr)
            self.assertEqual(explicit_res.stdout, "4\n")
            self.assertFalse(marker.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
