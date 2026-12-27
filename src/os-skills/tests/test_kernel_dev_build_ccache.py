#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""CLI regression tests for ccache Kbuild CC override in build-kernel.sh."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

BUILD_KERNEL_SH = Path(__file__).resolve().parents[1] / "devops/kernel-dev/scripts/build-kernel.sh"
REAL_TOOLS = ("cat", "cp", "cut", "dirname", "grep", "make", "mkdir", "rm", "sh", "tee", "tr")
KBUILD_STYLE_MAKEFILE = (
    "CC = $(CROSS_COMPILE)gcc\n\n"
    ".PHONY: defconfig tinyconfig olddefconfig bzImage Image modules\n"
    "defconfig tinyconfig olddefconfig bzImage Image modules:\n"
    "\t@$(CC) --target=$@\n"
)


def _write_exe(path: Path, body: str) -> None:
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(body)
    path.chmod(0o755)


def _prepare_env(
    root: Path,
    *,
    arch: str = "x86_64",
    version: str = "6.12.9",
    with_ccache: bool = True,
    ccache_fail_target: str = "",
    cross_compile: str = "",
) -> tuple[dict[str, str], Path]:
    bindir = root / "bin"
    bindir.mkdir()
    compiler_log = root / "compiler.log"
    compiler_log.write_text("", encoding="utf-8", newline="\n")
    out_dir, work_dir, log_file = root / "rpmbuild", root / "upstream-kernel", root / "build.log"
    os_release = root / "os-release"
    os_release.write_text(
        'ID="alinux"\nPRETTY_NAME="Alibaba Cloud Linux 4"\n', encoding="utf-8", newline="\n"
    )

    # Pre-seed cached source and Kbuild-style Makefile so tests exercise real GNU make offline.
    src_dir = work_dir / f"linux-{version}"
    src_dir.mkdir(parents=True)
    (work_dir / f"linux-{version}.tar.xz").write_text("cached\n", encoding="utf-8", newline="\n")
    (src_dir / "Makefile").write_text(KBUILD_STYLE_MAKEFILE, encoding="utf-8", newline="\n")

    compiler_name = f"{cross_compile}gcc"
    stubs = {
        "uname": f'#!/bin/sh\n[ "$1" = "-m" ] && echo {arch} || echo 6.6.102-5.3.alnx4.{arch}\n',
        "nproc": "#!/bin/sh\necho 4\n",
        "sudo": '#!/bin/sh\nexec "$@"\n',
        "yum": "#!/bin/sh\nexit 0\n",
        compiler_name: f'#!/bin/sh\necho "direct:{compiler_name} $*" >> "{compiler_log}"\n',
    }
    if with_ccache:
        fail_snippet = (
            f'if [ "$2" = "--target={ccache_fail_target}" ]; then\n'
            '  echo "simulated compile failure" >&2\n  exit 2\nfi\n'
            if ccache_fail_target
            else ""
        )
        stubs["ccache"] = (
            f'#!/bin/sh\necho "ccache:$*" >> "{compiler_log}"\n{fail_snippet}exit 0\n'
        )

    for name, body in stubs.items():
        _write_exe(bindir / name, body)
    for tool in REAL_TOOLS:
        real = shutil.which(tool)
        if real and not (bindir / tool).exists():
            os.symlink(real, bindir / tool)

    env = {
        "PATH": str(bindir),
        "HOME": str(root),
        "LC_ALL": "C",
        "TERM": "dumb",
        "OS_RELEASE_FILE": str(os_release),
        "OUTPUT_DIR": str(out_dir),
        "WORK_DIR": str(work_dir),
        "LOG_FILE": str(log_file),
    }
    if cross_compile:
        env["CROSS_COMPILE"] = cross_compile
    return env, compiler_log


def _run(bash: str, cwd: Path, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [bash, str(BUILD_KERNEL_SH), *args],
        cwd=str(cwd),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        timeout=30,
    )


@unittest.skipUnless(
    os.name == "posix" and shutil.which("bash") and shutil.which("make"),
    "requires POSIX bash and GNU make",
)
class KernelDevBuildCcacheTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bash = shutil.which("bash") or "bash"

    def test_upstream_passes_ccache_cc_override_through_kbuild_makefile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            env, compiler_log = _prepare_env(root, arch="x86_64", with_ccache=True)
            proc = _run(self.bash, root, env, "upstream", "6.12.9", "2", "defconfig")
            invocations = compiler_log.read_text(encoding="utf-8").splitlines()

        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("Ccache enabled for faster compilation (CC=ccache gcc)", proc.stdout)
        self.assertEqual(
            invocations,
            [
                "ccache:gcc --target=defconfig",
                "ccache:gcc --target=bzImage",
                "ccache:gcc --target=modules",
            ],
        )

    def test_upstream_aarch64_tinyconfig_and_cross_compile_keep_ccache_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            env, compiler_log = _prepare_env(
                root, arch="aarch64", with_ccache=True, cross_compile="aarch64-linux-gnu-"
            )
            proc = _run(self.bash, root, env, "upstream", "6.12.9", "2", "tinyconfig")
            invocations = compiler_log.read_text(encoding="utf-8").splitlines()

        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(
            "Ccache enabled for faster compilation (CC=ccache aarch64-linux-gnu-gcc)", proc.stdout
        )
        self.assertEqual(
            invocations,
            [
                "ccache:aarch64-linux-gnu-gcc --target=tinyconfig",
                "ccache:aarch64-linux-gnu-gcc --target=Image",
                "ccache:aarch64-linux-gnu-gcc --target=modules",
            ],
        )

    def test_upstream_without_ccache_uses_default_kbuild_compiler(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            env, compiler_log = _prepare_env(root, arch="x86_64", with_ccache=False)
            proc = _run(self.bash, root, env, "upstream", "6.12.9", "2", "defconfig")
            invocations = compiler_log.read_text(encoding="utf-8").splitlines()

        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("Ccache enabled", proc.stdout)
        self.assertEqual(
            invocations,
            [
                "direct:gcc --target=defconfig",
                "direct:gcc --target=bzImage",
                "direct:gcc --target=modules",
            ],
        )

    def test_upstream_propagates_make_failure_when_ccache_is_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            env, compiler_log = _prepare_env(
                root, arch="x86_64", with_ccache=True, ccache_fail_target="bzImage"
            )
            proc = _run(self.bash, root, env, "upstream", "6.12.9", "2", "defconfig")
            invocations = compiler_log.read_text(encoding="utf-8").splitlines()

        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("Upstream build completed", proc.stdout)
        self.assertEqual(
            invocations,
            ["ccache:gcc --target=defconfig", "ccache:gcc --target=bzImage"],
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
