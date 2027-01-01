#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""CLI regression tests for Debian/Ubuntu and RPM package flows in setup.sh."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SETUP_SH = Path(__file__).resolve().parents[1] / "devops" / "kernel-dev" / "scripts" / "setup.sh"
DEB_KERNEL, RPM_KERNEL = "6.8.0-51-generic", "6.6.102-5.3.1.alnx4.x86_64"
DEB_COMMON = {
    "gcc", "g++", "make", "binutils", "flex", "bison", "libelf-dev", "libssl-dev",
    "libncurses-dev", "bc", "dwarves", "perl", "python3", "kmod", "python3-dev",
    "git", "ccache", "wget", "curl",
}
RPM_COMMON = {
    "gcc", "gcc-c++", "make", "binutils", "flex", "bison", "elfutils-libelf-devel", "openssl-devel",
    "ncurses-devel", "bc", "dwarves", "perl", "python3", "kmod", "python3-devel",
    "git", "wget", "curl",
}
REAL_TOOLS = ("dirname", "readlink", "env")
MANAGER_STUB = (
    "#!/bin/sh\n"
    'printf "%s %s %s\\n" "${0##*/}" "${DEBIAN_FRONTEND:-default}" "$*" >> "$PKG_LOG"\n'
    'if [ "$1" = "update" ]; then exit "${UPDATE_STATUS:-0}"; fi\n'
    'case "$3" in\n'
    '    linux-headers-*|kernel-devel-*) exit "${KERNEL_STATUS:-0}" ;;\n'
    '    *) exit "${COMMON_STATUS:-0}" ;;\n'
    "esac\n"
)


def _prepare_env(
    root: Path,
    kernel_ver: str,
    os_release: str,
    stubs: dict[str, str],
    *,
    with_gcc: bool = True,
    gcc_stub: str = '#!/bin/sh\necho "gcc (Ubuntu 13.2.0) 13.2.0"\n',
) -> tuple[dict[str, str], Path]:
    bindir = root / "bin"
    bindir.mkdir()
    all_stubs = {
        "uname": f'#!/bin/sh\n[ "$1" = "-m" ] && echo x86_64 || echo {kernel_ver}\n',
        "sudo": '#!/bin/sh\nexec "$@"\n',
        "make": '#!/bin/sh\necho "GNU Make 4.3"\n',
        "kmod": '#!/bin/sh\necho "kmod version 31"\n',
        **stubs,
    }
    if with_gcc:
        all_stubs["gcc"] = gcc_stub
    for name, body in all_stubs.items():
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
    pkg_log = root / "pkg.log"
    pkg_log.write_text("", encoding="utf-8", newline="\n")
    return {
        "PATH": str(bindir), "HOME": str(root), "LC_ALL": "C", "TERM": "dumb",
        "OS_RELEASE_FILE": str(os_release_file), "KERNEL_BUILD_DIR": str(build_dir), "PKG_LOG": str(pkg_log),
    }, pkg_log


def _run_setup(bash: str, cwd: Path, env: dict[str, str], stdin_text: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [bash, str(SETUP_SH)], cwd=str(cwd), env=env, input=stdin_text,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", timeout=30,
    )


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "requires POSIX bash")
class KernelDevSetupDebianTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bash = shutil.which("bash") or "bash"

    def test_debian_setup_prefers_apt_get_updates_index_and_installs_packages(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            env, pkg_log = _prepare_env(
                root, DEB_KERNEL, 'ID=ubuntu\nPRETTY_NAME="Ubuntu 24.04 LTS"\n',
                {"apt-get": MANAGER_STUB, "dpkg-query": "#!/bin/sh\nexit 0\n", "dnf": MANAGER_STUB, "yum": MANAGER_STUB},
            )
            proc = _run_setup(self.bash, root, env, stdin_text="y\n")
            calls = pkg_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("Setup Complete!", proc.stdout)
        self.assertEqual(len(calls), 3, calls)
        self.assertEqual(calls[0], "apt-get default update")
        self.assertTrue(calls[1].startswith("apt-get noninteractive install -y "), calls[1])
        tokens = calls[1].split()[4:]
        self.assertEqual(set(tokens), DEB_COMMON)
        self.assertEqual(tokens.count("dwarves"), 1)
        self.assertNotIn("pahole", tokens)
        self.assertEqual(calls[2], f"apt-get noninteractive install -y linux-headers-{DEB_KERNEL}")
        self.assertFalse(any(line.startswith(("dnf ", "yum ")) for line in calls), calls)

    def test_debian_apt_update_failure_aborts_before_installing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            env, pkg_log = _prepare_env(
                root, DEB_KERNEL, 'ID=debian\nPRETTY_NAME="Debian GNU/Linux 12"\n',
                {"apt-get": MANAGER_STUB, "dpkg-query": "#!/bin/sh\nexit 0\n"},
            )
            env["UPDATE_STATUS"] = "100"
            proc = _run_setup(self.bash, root, env, stdin_text="y\n")
            calls = pkg_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("Failed to update package index", proc.stderr)
        self.assertEqual(calls, ["apt-get default update"])
        self.assertNotIn("Setup Complete", proc.stdout)

    def test_debian_common_and_header_install_failures_abort_with_diagnostics(self) -> None:
        cases = (
            ("common", {"COMMON_STATUS": "1"}, "Failed to install common packages", 2),
            ("headers", {"KERNEL_STATUS": "1"}, f"linux-headers-{DEB_KERNEL}", 3),
        )
        for label, extra_env, expected_err, expected_calls in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                env, pkg_log = _prepare_env(
                    root, DEB_KERNEL, 'ID=ubuntu\nPRETTY_NAME="Ubuntu 24.04 LTS"\n',
                    {"apt-get": MANAGER_STUB, "dpkg-query": "#!/bin/sh\nexit 0\n"},
                )
                env.update(extra_env)
                proc = _run_setup(self.bash, root, env, stdin_text="y\n")
                calls = pkg_log.read_text(encoding="utf-8").splitlines()
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn(expected_err, proc.stderr)
                self.assertEqual(len(calls), expected_calls, calls)
                self.assertNotIn("Setup Complete", proc.stdout)
                if label == "headers":
                    self.assertNotIn("kernel-devel", proc.stdout + proc.stderr)

    def test_debian_gcc_failure_prints_valid_apt_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            env, _ = _prepare_env(
                root, DEB_KERNEL, 'ID=ubuntu\nPRETTY_NAME="Ubuntu 24.04 LTS"\n',
                {"apt-get": MANAGER_STUB, "dpkg-query": "#!/bin/sh\nexit 0\n"},
                gcc_stub="#!/bin/sh\nexit 127\n",
            )
            proc_broken = _run_setup(self.bash, root, env, stdin_text="y\n")
        self.assertEqual(proc_broken.returncode, 1, proc_broken.stdout + proc_broken.stderr)
        self.assertIn("apt-get install --reinstall -y gcc", proc_broken.stderr)
        self.assertNotIn("apt-get reinstall -y gcc", proc_broken.stdout + proc_broken.stderr)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            env, _ = _prepare_env(
                root, DEB_KERNEL, 'ID=ubuntu\nPRETTY_NAME="Ubuntu 24.04 LTS"\n',
                {"apt-get": MANAGER_STUB, "dpkg-query": "#!/bin/sh\nexit 0\n"},
                with_gcc=False,
            )
            proc_missing = _run_setup(self.bash, root, env, stdin_text="y\n")
        self.assertEqual(proc_missing.returncode, 1, proc_missing.stdout + proc_missing.stderr)
        self.assertIn("apt-get install -y gcc", proc_missing.stdout + proc_missing.stderr)

    def test_rpm_setup_uses_shared_package_lists_and_reinstall_hint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            env, pkg_log = _prepare_env(
                root, RPM_KERNEL, 'ID="alinux"\nPRETTY_NAME="Alibaba Cloud Linux 4"\n',
                {"dnf": MANAGER_STUB},
            )
            proc = _run_setup(self.bash, root, env)
            calls = pkg_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(len(calls), 2, calls)
        self.assertTrue(calls[0].startswith("dnf default install -y "), calls[0])
        self.assertEqual(set(calls[0].split()[4:]), RPM_COMMON)
        self.assertEqual(calls[1], f"dnf default install -y kernel-devel-{RPM_KERNEL} kernel-headers-{RPM_KERNEL}")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            env, _ = _prepare_env(
                root, RPM_KERNEL, 'ID="alinux"\nPRETTY_NAME="Alibaba Cloud Linux 4"\n',
                {"dnf": MANAGER_STUB}, gcc_stub="#!/bin/sh\nexit 127\n",
            )
            proc_broken = _run_setup(self.bash, root, env)
        self.assertEqual(proc_broken.returncode, 1, proc_broken.stdout + proc_broken.stderr)
        self.assertIn("dnf reinstall -y gcc", proc_broken.stderr)

    def test_debian_old_make_fails_setup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            env, _ = _prepare_env(
                root, DEB_KERNEL, 'ID=ubuntu\nPRETTY_NAME="Ubuntu 24.04 LTS"\n',
                {
                    "apt-get": MANAGER_STUB,
                    "dpkg-query": "#!/bin/sh\nexit 0\n",
                    "make": '#!/bin/sh\necho "GNU Make 3.82"\n',
                },
            )
            proc = _run_setup(self.bash, root, env, stdin_text="y\n")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("Make >= 4.0 required", proc.stderr)
        self.assertNotIn("Setup Complete", proc.stdout)

    def test_missing_package_manager_aborts_before_installing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            env, _ = _prepare_env(root, RPM_KERNEL, 'ID="alinux"\nPRETTY_NAME="Alibaba Cloud Linux 4"\n', {})
            proc = _run_setup(self.bash, root, env)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("no supported package manager found (apt-get, dnf or yum)", proc.stderr)
        self.assertNotIn("Installing common packages", proc.stdout)
        self.assertNotIn("Setup Complete", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
