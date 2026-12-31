#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for literal tilde expansion in KERNEL_BUILD_DIR overrides."""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_kernel_dev_install_deps import run_install_deps  # noqa: E402
from test_kernel_dev_setup import run_setup  # noqa: E402
from test_kernel_dev_verify_env import run_verify_env  # noqa: E402

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "devops" / "kernel-dev" / "scripts"
CHECK_ENV_SH = SCRIPTS_DIR / "check-env.sh"
KERNEL_VER = "9.9.9-fake"


def _make_kbuild(directory: Path) -> Path:
    directory.mkdir(parents=True)
    (directory / "Makefile").write_text("# stub kbuild\n", encoding="utf-8")
    (directory / "Module.symvers").write_text("", encoding="utf-8")
    return directory


def _run_check_env(root: Path, bash: str, kernel_build_dir: str) -> subprocess.CompletedProcess[str]:
    bindir = root / "bin"
    bindir.mkdir()
    stubs = {
        "uname": f'#!/bin/sh\ncase "$1" in\n-m) echo x86_64 ;;\n-r) echo {KERNEL_VER} ;;\nesac\n',
        "rpm": "#!/bin/sh\necho 1.0.0\nexit 0\n",
        "gcc": "#!/bin/sh\necho 'gcc (fake) 12.0'\n",
    }
    for name, body in stubs.items():
        path = bindir / name
        path.write_text(body, encoding="utf-8", newline="\n")
        path.chmod(0o755)
    for tool in ("bash", "dirname", "grep", "cut", "head", "readlink"):
        real = shutil.which(tool)
        if real and not (bindir / tool).exists():
            os.symlink(real, bindir / tool)
    shutil.copy(SCRIPTS_DIR / "packages.sh", root)
    text = CHECK_ENV_SH.read_text(encoding="utf-8").replace(
        'BUILD_DIR="/lib/modules/$KERNEL_VER/build"',
        f'BUILD_DIR="{root}/lib/modules/$KERNEL_VER/build"',
    )
    script = root / "check-env-under-test.sh"
    script.write_text(text, encoding="utf-8", newline="\n")
    script.chmod(0o755)
    env = {
        "PATH": str(bindir),
        "HOME": str(root),
        "LC_ALL": "C",
        "TERM": "dumb",
        "KERNEL_BUILD_DIR": kernel_build_dir,
    }
    return subprocess.run(
        [bash, str(script)],
        cwd=str(root),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=60,
    )


class TestKernelBuildDirTilde(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bash = shutil.which("bash")
        if not cls.bash or not CHECK_ENV_SH.is_file():
            raise unittest.SkipTest("bash or kernel-dev scripts unavailable")

    def test_setup_expands_tilde_in_kernel_build_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            build = _make_kbuild(root / "kbuild")
            proc = run_setup(
                root,
                True,
                self.bash,
                build_dir_mode="missing",
                kernel_build_dir="~/kbuild",
            )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(str(build), proc.stdout)
        self.assertNotIn("not found: ~/kbuild", proc.stdout + proc.stderr)

    def test_verify_env_expands_tilde_in_kernel_build_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            build = _make_kbuild(root / "kbuild")
            proc = run_verify_env(
                root,
                self.bash,
                build_dir_mode="missing",
                env_extra={"KERNEL_BUILD_DIR": "~/kbuild"},
            )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(f"Build directory exists: {build}", proc.stdout)
        self.assertNotIn("~/kbuild", proc.stdout + proc.stderr)

    def test_install_deps_expands_tilde_in_kernel_build_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            build = _make_kbuild(root / "kbuild")
            proc = run_install_deps(
                root,
                self.bash,
                build_dir_mode="missing",
                extra_env={"KERNEL_BUILD_DIR": "~/kbuild"},
            )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("Kernel build directory verified", proc.stdout)
        self.assertIn(f"Using KERNEL_BUILD_DIR override: {build}", proc.stdout)

    def test_install_deps_expands_bare_tilde_to_home(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "Makefile").write_text("# stub kbuild\n", encoding="utf-8")
            proc = run_install_deps(
                root,
                self.bash,
                build_dir_mode="missing",
                extra_env={"KERNEL_BUILD_DIR": "~"},
            )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("Kernel build directory verified", proc.stdout)
        self.assertIn(f"Using KERNEL_BUILD_DIR override: {root}", proc.stdout)

    def test_install_deps_keeps_diagnostics_when_home_is_empty_or_unset(self) -> None:
        for label, home in (("empty", ""), ("unset", None)):
            with self.subTest(home=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                if home is not None:
                    proc = run_install_deps(
                        root,
                        self.bash,
                        build_dir_mode="missing",
                        extra_env={"HOME": home, "KERNEL_BUILD_DIR": "~/kbuild"},
                    )
                else:
                    run_install_deps(
                        root,
                        self.bash,
                        build_dir_mode="missing",
                        extra_env={"KERNEL_BUILD_DIR": "~/kbuild"},
                    )
                    env = {
                        "PATH": str(root / "bin"),
                        "TMPDIR": str(root),
                        "LC_ALL": "C",
                        "TERM": "dumb",
                        "KERNEL_BUILD_DIR": "~/kbuild",
                    }
                    proc = subprocess.run(
                        [self.bash, "./scripts/install-deps.sh"],
                        cwd=str(root),
                        env=env,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        timeout=60,
                    )
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn("Kernel build directory not found", proc.stdout)
                self.assertIn("~/kbuild", proc.stdout)
                self.assertIn("Installation Incomplete", proc.stdout)

    def test_check_env_expands_tilde_in_kernel_build_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            build = _make_kbuild(root / "kbuild")
            proc = _run_check_env(root, self.bash, "~/kbuild")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(f"{build} -> ", proc.stdout)
        self.assertNotIn("~/kbuild", proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
