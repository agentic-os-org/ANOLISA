#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for shared Debian/RPM package queries in verify-env.sh and check-env.sh."""

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "devops" / "kernel-dev" / "scripts"
VERIFY_ENV_SH = SCRIPTS_DIR / "verify-env.sh"
CHECK_ENV_SH = SCRIPTS_DIR / "check-env.sh"
DEB_KERNEL, RPM_KERNEL = "6.8.0-51-generic", "6.6.102-5.3.1.alnx4.x86_64"
DEB_REQUIRED = {
    "gcc", "g++", "make", "binutils", "flex", "bison", "libelf-dev",
    "libssl-dev", "libncurses-dev", "bc", "dwarves", "perl", "python3", "kmod",
}
DEB_COMMON_ONLY = {"python3-dev", "git", "ccache", "wget", "curl"}
DEB_COMMON = DEB_REQUIRED | DEB_COMMON_ONLY
REAL_TOOLS = ("dirname", "readlink", "mktemp", "cat", "rm", "grep", "cut", "head")
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _prepare_fixture(root: Path, kernel_ver: str, os_release: str, stubs: dict[str, str]) -> dict[str, str]:
    bindir, plugin_dir = root / "bin", root / "gcc-plugin"
    bindir.mkdir()
    plugin_dir.mkdir()
    base = {
        "uname": f'#!/bin/sh\n[ "$1" = "-m" ] && echo x86_64 || echo {kernel_ver}\n',
        "gcc": f'#!/bin/sh\n[ "$1" = "-print-file-name=plugin" ] && {{ echo "{plugin_dir}"; exit 0; }}\necho "gcc (Ubuntu 13.2.0) 13.2.0"\n',
        "cc": "#!/bin/sh\nexit 0\n",
        "make": '#!/bin/sh\n[ "$1" = "--version" ] && { echo "GNU Make 4.3"; exit 0; }\necho m > test_module.ko\n',
        "kmod": '#!/bin/sh\necho "kmod version 31"\n',
        "git": '#!/bin/sh\necho "git version 2.43.0"\n',
        "ccache": '#!/bin/sh\necho "ccache version 4.9"\n',
        **stubs,
    }
    for name, body in base.items():
        exe = bindir / name
        exe.write_text(body, encoding="utf-8", newline="\n")
        exe.chmod(0o755)
    for tool in REAL_TOOLS:
        real = shutil.which(tool)
        if real and not (bindir / tool).exists():
            os.symlink(real, bindir / tool)
    os_release_file = root / "os-release"
    os_release_file.write_text(os_release, encoding="utf-8", newline="\n")
    build_dir = root / "lib" / "modules" / kernel_ver / "build"
    build_dir.mkdir(parents=True)
    (build_dir / "Makefile").write_text("all:\n", encoding="utf-8", newline="\n")
    (build_dir / "Module.symvers").write_text("", encoding="utf-8", newline="\n")
    headers_dir = root / "usr" / "include" / "linux"
    headers_dir.mkdir(parents=True)
    (headers_dir / "version.h").write_text("#define LINUX_VERSION_CODE 0\n", encoding="utf-8", newline="\n")
    return {
        "PATH": str(bindir), "HOME": str(root), "TMPDIR": str(root), "LC_ALL": "C", "TERM": "dumb",
        "OS_RELEASE_FILE": str(os_release_file), "KERNEL_HEADERS_DIR": str(headers_dir), "KERNEL_BUILD_DIR": str(build_dir),
    }


def _run_cli(bash: str, script: Path, cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [bash, str(script)], cwd=str(cwd), env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", timeout=30,
    )


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "requires POSIX bash")
class KernelDevVerifyDebianTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bash = shutil.which("bash") or "bash"

    def test_verify_env_succeeds_on_debian_and_prefers_dpkg_over_rpm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            queried, rpm_called = root / "queried.log", root / "rpm-called"
            env = _prepare_fixture(root, DEB_KERNEL, 'ID=ubuntu\nPRETTY_NAME="Ubuntu 24.04 LTS"\n', {
                "apt-get": "#!/bin/sh\nexit 0\n", "rpm": f'#!/bin/sh\n: > "{rpm_called}"\nexit 1\n',
                "dpkg": '#!/bin/sh\n[ "$1" = "--print-architecture" ] && echo amd64\n',
                "dpkg-query": f'#!/bin/sh\necho "$3" >> "{queried}"\n[ "$3" = "perl" ] && echo "all ok installed" || echo "amd64 ok installed"\n',
            })
            proc = _run_cli(self.bash, VERIFY_ENV_SH, root, env)
            plain = ANSI_RE.sub("", proc.stdout)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertFalse(rpm_called.exists())
            self.assertNotIn("rpm command not found", plain)
            self.assertIn(f"✓ linux-headers-{DEB_KERNEL}", plain)
            self.assertEqual(set(queried.read_text(encoding="utf-8").splitlines()), DEB_COMMON | {f"linux-headers-{DEB_KERNEL}"})

    def test_verify_env_rejects_foreign_arch_incomplete_and_missing_headers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            env = _prepare_fixture(root, DEB_KERNEL, 'ID=ubuntu\nPRETTY_NAME="Ubuntu 24.04 LTS"\n', {
                "apt-get": "#!/bin/sh\nexit 0\n",
                "dpkg": '#!/bin/sh\n[ "$1" = "--print-architecture" ] && echo amd64\n',
                "dpkg-query": (
                    '#!/bin/sh\ncase "$3" in\n  libelf-dev) echo "i386 ok installed" ;;\n'
                    '  make) echo "amd64 ok config-files" ;;\n  bison) echo "amd64 reinstreq installed" ;;\n'
                    '  linux-headers-*) exit 1 ;;\n  *) echo "amd64 ok installed" ;;\nesac\n'
                ),
            })
            proc = _run_cli(self.bash, VERIFY_ENV_SH, root, env)
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            for pkg in ("libelf-dev", "make", "bison", f"linux-headers-{DEB_KERNEL}"):
                self.assertIn(f"{pkg} (missing)", proc.stdout)

    def test_verify_env_rejects_missing_common_only_packages(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            missing = ("python3-dev", "git", "ccache", "wget", "curl")
            cases = " ".join(f"{pkg}) exit 1 ;;" for pkg in missing)
            env = _prepare_fixture(root, DEB_KERNEL, 'ID=ubuntu\nPRETTY_NAME="Ubuntu 24.04 LTS"\n', {
                "apt-get": "#!/bin/sh\nexit 0\n",
                "dpkg": '#!/bin/sh\n[ "$1" = "--print-architecture" ] && echo amd64\n',
                "dpkg-query": f'#!/bin/sh\ncase "$3" in\n  {cases}\n  *) echo "amd64 ok installed" ;;\nesac\n',
            })
            proc = _run_cli(self.bash, VERIFY_ENV_SH, root, env)
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            for pkg in missing:
                self.assertIn(f"{pkg} (missing)", proc.stdout)
            self.assertNotIn("Environment is ready", proc.stdout)

    def test_verify_env_accepts_only_dwarves_or_only_pahole_on_debian(self) -> None:
        cases = (
            ("only_dwarves", "pahole) exit 1 ;;", 0),
            ("only_pahole", "dwarves) exit 1 ;;", 0),
            ("neither_installed", "dwarves|pahole) exit 1 ;;", 1),
            (
                "foreign_arch_pahole_only",
                'dwarves) exit 1 ;;\n  pahole) echo "i386 ok installed" ;;',
                1,
            ),
        )
        for label, branch, expected_rc in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                env = _prepare_fixture(root, DEB_KERNEL, 'ID=ubuntu\nPRETTY_NAME="Ubuntu 22.04 LTS"\n', {
                    "apt-get": "#!/bin/sh\nexit 0\n",
                    "dpkg": '#!/bin/sh\n[ "$1" = "--print-architecture" ] && echo amd64\n',
                    "dpkg-query": f'#!/bin/sh\ncase "$3" in\n  {branch}\n  *) echo "amd64 ok installed" ;;\nesac\n',
                })
                proc = _run_cli(self.bash, VERIFY_ENV_SH, root, env)
                plain = ANSI_RE.sub("", proc.stdout)
                self.assertEqual(proc.returncode, expected_rc, proc.stdout + proc.stderr)
                if expected_rc == 0:
                    self.assertIn("✓ dwarves", plain)
                    self.assertNotIn("dwarves (missing)", plain)
                    self.assertNotIn("pahole (missing)", plain)
                    self.assertIn("Environment is ready", plain)
                else:
                    self.assertEqual(plain.count("dwarves (missing)"), 1, plain)
                    self.assertNotIn("Environment is ready", plain)

    def test_verify_and_check_env_agree_on_arch_and_missing_query_tools(self) -> None:
        cases = (
            ({"apt-get": "#!/bin/sh\nexit 0\n", "dpkg": "#!/bin/sh\nexit 1\n", "dpkg-query": '#!/bin/sh\necho "amd64 ok installed"\n'},
             "cannot determine native Debian package architecture", "cannot determine native Debian package architecture"),
            ({}, "rpm command not found", "Install dpkg-query or rpm"),
        )
        for stubs, verify_msg, check_msg in cases:
            with self.subTest(verify_msg=verify_msg), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                env = _prepare_fixture(root, DEB_KERNEL, 'ID=ubuntu\nPRETTY_NAME="Ubuntu 24.04 LTS"\n', stubs)
                verify_proc, check_proc = _run_cli(self.bash, VERIFY_ENV_SH, root, env), _run_cli(self.bash, CHECK_ENV_SH, root, env)
                self.assertEqual(verify_proc.returncode, 1, verify_proc.stdout + verify_proc.stderr)
                self.assertEqual(check_proc.returncode, 1, check_proc.stdout + check_proc.stderr)
                self.assertIn(verify_msg, verify_proc.stdout)
                self.assertIn(check_msg, check_proc.stderr)

    def test_verify_env_preserves_rpm_checks_on_alinux(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            env = _prepare_fixture(root, RPM_KERNEL, 'ID=alinux\nPRETTY_NAME="Alibaba Cloud Linux 4"\n', {
                "dnf": "#!/bin/sh\nexit 0\n",
                "rpm": f'#!/bin/sh\n[ "$2" = "kernel-devel-{RPM_KERNEL}" ] && exit 1\necho "12.3.1"\n',
            })
            proc = _run_cli(self.bash, VERIFY_ENV_SH, root, env)
            plain = ANSI_RE.sub("", proc.stdout)
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("OS: Alibaba Cloud Linux 4", plain)
            self.assertIn("gcc (12.3.1)", plain)
            self.assertIn(f"✗ kernel-devel-{RPM_KERNEL}", plain)
            self.assertIn(f"✓ kernel-headers-{RPM_KERNEL}", plain)


if __name__ == "__main__":
    unittest.main()
