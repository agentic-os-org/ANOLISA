#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for kernel-dev install-deps.sh build directory verification."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

INSTALL_DEPS_SH = (
    Path(__file__).resolve().parents[1]
    / "devops"
    / "kernel-dev"
    / "scripts"
    / "install-deps.sh"
)

KERNEL_VER = "6.6.102-5.3.1.alnx4.x86_64"
REAL_TOOLS = ("grep", "dirname")


def run_install_deps(
    root: Path,
    bash: str,
    *,
    build_dir_mode: str,
    arch: str = "x86_64",
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    bindir = root / "bin"
    bindir.mkdir()

    stubs = {
        "uname": (
            "#!/bin/sh\n"
            'case "$1" in\n'
            '  -m) printf "%s\\n" "$TEST_ARCH" ;;\n'
            f"  -r) echo {KERNEL_VER} ;;\n"
            "  *)  echo Linux ;;\n"
            "esac\n"
        ),
        "yum": "#!/bin/sh\n: > yum-ran\n",
    }
    for name, body in stubs.items():
        stub = bindir / name
        stub.write_text(body, encoding="utf-8")
        stub.chmod(0o755)

    for tool in REAL_TOOLS:
        real = shutil.which(tool)
        if real:
            os.symlink(real, bindir / tool)

    etc = root / "etc"
    etc.mkdir()
    (etc / "os-release").write_text(
        'NAME="Alibaba Cloud Linux"\nID="alinux"\nVERSION_ID="4.0"\n',
        encoding="utf-8",
    )

    build_dir = root / "lib" / "modules" / KERNEL_VER / "build"
    build_dir.parent.mkdir(parents=True)
    if build_dir_mode == "valid_symlink":
        target = root / "usr" / "src" / "kernels" / KERNEL_VER
        target.mkdir(parents=True)
        (target / "Makefile").write_text("# stub kbuild\n", encoding="utf-8")
        build_dir.symlink_to(target, target_is_directory=True)
    elif build_dir_mode == "dangling_symlink":
        build_dir.symlink_to(root / "usr" / "src" / "kernels" / KERNEL_VER)
    elif build_dir_mode == "symlink_to_file":
        not_a_dir = root / "not-a-build-dir"
        not_a_dir.write_text("file\n", encoding="utf-8")
        build_dir.symlink_to(not_a_dir)
    elif build_dir_mode == "empty_dir":
        build_dir.mkdir()
    elif build_dir_mode == "missing":
        pass
    else:
        raise ValueError(f"unsupported build_dir_mode: {build_dir_mode}")

    shutil.copy(INSTALL_DEPS_SH.with_name("packages.sh"), root)
    source = INSTALL_DEPS_SH.read_text(encoding="utf-8")
    source = source.replace('[ "$EUID" -ne 0 ]', "false")
    source = source.replace("/etc/os-release", str(root / "etc" / "os-release"))
    source = source.replace("/lib/modules/", str(root / "lib" / "modules") + os.sep)
    script = root / "install-deps-under-test.sh"
    script.write_text(source, encoding="utf-8")
    script.chmod(0o755)

    env = {
        "PATH": str(bindir),
        "HOME": str(root),
        "TMPDIR": str(root),
        "LC_ALL": "C",
        "TERM": "dumb",
        "TEST_ARCH": arch,
    }
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [bash, str(script)],
        cwd=str(root),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        timeout=60,
    )


class TestKernelDevInstallDeps(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not INSTALL_DEPS_SH.is_file():
            raise unittest.SkipTest(f"missing script: {INSTALL_DEPS_SH}")
        cls.bash = shutil.which("bash")
        if not cls.bash:
            raise unittest.SkipTest("bash not available")

    def test_valid_build_symlink_with_makefile_is_verified(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_install_deps(Path(tmp).resolve(), self.bash, build_dir_mode="valid_symlink")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("Kernel build directory verified", proc.stdout)
        self.assertIn("Installation Complete!", proc.stdout)

    def test_dangling_build_symlink_fails_incomplete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_install_deps(Path(tmp).resolve(), self.bash, build_dir_mode="dangling_symlink")
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("Kernel build directory verified", proc.stdout)
        self.assertIn("symlink is broken", proc.stdout)
        self.assertIn("Installation Incomplete", proc.stdout)

    def test_symlink_to_regular_file_fails_incomplete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_install_deps(Path(tmp).resolve(), self.bash, build_dir_mode="symlink_to_file")
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("Kernel build directory verified", proc.stdout)
        self.assertIn("not a directory", proc.stdout)
        self.assertIn("Installation Incomplete", proc.stdout)

    def test_empty_build_dir_without_makefile_fails_incomplete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_install_deps(Path(tmp).resolve(), self.bash, build_dir_mode="empty_dir")
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("Kernel build directory verified", proc.stdout)
        self.assertIn("missing Kbuild Makefile", proc.stdout)
        self.assertIn("Installation Incomplete", proc.stdout)

    def test_missing_build_dir_fails_incomplete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_install_deps(Path(tmp).resolve(), self.bash, build_dir_mode="missing")
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("Kernel build directory verified", proc.stdout)
        self.assertIn("Kernel build directory not found", proc.stdout)
        self.assertIn("Installation Incomplete", proc.stdout)
        self.assertIn(f"kernel-devel-{KERNEL_VER}", proc.stdout)
        self.assertIn(f"kernel-headers-{KERNEL_VER}", proc.stdout)

    def test_kernel_build_dir_override_verifies_custom_kbuild_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            custom = root / "custom-kbuild"
            custom.mkdir()
            (custom / "Makefile").write_text("# stub kbuild" + chr(10), encoding="utf-8")
            proc = run_install_deps(
                root,
                self.bash,
                build_dir_mode="missing",
                extra_env={"KERNEL_BUILD_DIR": str(custom)},
            )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("Kernel build directory verified", proc.stdout)
        self.assertIn("Installation Complete!", proc.stdout)

    def test_kernel_build_dir_override_missing_makefile_fails_incomplete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            custom = root / "custom-kbuild"
            custom.mkdir()
            proc = run_install_deps(
                root,
                self.bash,
                build_dir_mode="valid_symlink",
                extra_env={"KERNEL_BUILD_DIR": str(custom)},
            )
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("Kernel build directory verified", proc.stdout)
        self.assertIn("missing Kbuild Makefile", proc.stdout)
        self.assertIn("Installation Incomplete", proc.stdout)

    def test_kernel_build_dir_override_with_newline_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            custom = root / "custom-kbuild"
            custom.mkdir()
            (custom / "Makefile").write_text("# stub kbuild" + chr(10), encoding="utf-8")
            proc = run_install_deps(
                root,
                self.bash,
                build_dir_mode="missing",
                extra_env={"KERNEL_BUILD_DIR": str(custom) + chr(10) + "INJECTED"},
            )
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("Kernel build directory verified", proc.stdout)
        self.assertIn("must not contain newlines or control characters", proc.stdout)
        self.assertIn("Installation Incomplete", proc.stdout)
        self.assertNotIn("Using KERNEL_BUILD_DIR override", proc.stdout)
        self.assertNotIn(str(custom), proc.stdout)
        self.assertNotIn(custom.name, proc.stdout)
        self.assertNotIn("INJECTED", proc.stdout)
        self.assertNotIn(str(custom) + chr(10) + "INJECTED", proc.stdout)

    @unittest.skipIf(os.name == "nt", "raw byte environment values are POSIX-only")
    def test_kernel_build_dir_override_raw_c1_byte_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            raw = os.fsdecode(b"missing\x9b[31m")
            proc = run_install_deps(
                root,
                self.bash,
                build_dir_mode="valid_symlink",
                extra_env={"KERNEL_BUILD_DIR": raw},
            )
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("Kernel build directory verified", proc.stdout)
        self.assertIn("must not contain newlines or control characters", proc.stdout)
        self.assertIn("Installation Incomplete", proc.stdout)
        self.assertNotIn("Using KERNEL_BUILD_DIR override", proc.stdout)
        self.assertNotIn(raw, proc.stdout + proc.stderr)
        self.assertNotIn(chr(0x9B), proc.stdout + proc.stderr)

    def test_kernel_build_dir_override_backslash_escape_is_printed_verbatim(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            custom = root / "custom-kbuild"
            override = str(custom) + chr(92) + "033[31m"
            proc = run_install_deps(
                root,
                self.bash,
                build_dir_mode="valid_symlink",
                extra_env={"KERNEL_BUILD_DIR": override},
            )
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("Kernel build directory verified", proc.stdout)
        self.assertIn("Kernel build directory not found", proc.stdout)
        self.assertIn("Installation Incomplete", proc.stdout)
        self.assertIn(override, proc.stdout)
        self.assertNotIn(chr(27) + "[31m", proc.stdout)

    def test_default_build_dir_is_verified_without_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_install_deps(
                Path(tmp).resolve(),
                self.bash,
                build_dir_mode="valid_symlink",
            )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("Kernel build directory verified", proc.stdout)

    def test_supported_architectures_reach_verification(self) -> None:
        for arch in ("x86_64", "aarch64"):
            with self.subTest(arch=arch), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                proc = run_install_deps(
                    root, self.bash, build_dir_mode="valid_symlink", arch=arch
                )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn(f"Architecture: {arch}", proc.stdout)
                self.assertTrue((root / "yum-ran").exists())
                self.assertIn("Kernel build directory verified", proc.stdout)

    def test_unsupported_machines_stop_before_package_operations(self) -> None:
        for arch in ("riscv64", "ppc64le", "i686", "s390x"):
            with self.subTest(arch=arch), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                proc = run_install_deps(
                    root, self.bash, build_dir_mode="valid_symlink", arch=arch
                )
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn(f"Unsupported architecture: {arch}", proc.stderr)
                self.assertIn("Supported: x86_64, aarch64", proc.stderr)
                self.assertFalse((root / "yum-ran").exists())

    def test_only_exact_uname_names_match(self) -> None:
        for arch in ("amd64", "arm64", "X86_64", "aarch64_be", "x86_64-v3"):
            with self.subTest(arch=arch), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                proc = run_install_deps(
                    root, self.bash, build_dir_mode="missing", arch=arch
                )
                self.assertEqual(proc.returncode, 1)
                self.assertIn(f"Unsupported architecture: {arch}", proc.stderr)
                self.assertNotIn("Installation Incomplete", proc.stdout)
                self.assertFalse((root / "yum-ran").exists())

    def test_malformed_machine_is_distinct_from_unsupported_machine(self) -> None:
        for arch in ("", "x86 64", "arm/64", "x86_64\nother"):
            with self.subTest(arch=arch), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                proc = run_install_deps(
                    root, self.bash, build_dir_mode="valid_symlink", arch=arch
                )
                self.assertEqual(proc.returncode, 1)
                self.assertIn("invalid host architecture from uname -m", proc.stderr)
                self.assertNotIn("Unsupported architecture", proc.stderr)
                self.assertFalse((root / "yum-ran").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
