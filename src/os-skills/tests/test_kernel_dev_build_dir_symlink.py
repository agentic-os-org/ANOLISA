#!/usr/bin/env python3
"""Regression tests for dangling /lib/modules/<ver>/build symlinks in kernel-dev scripts.

On Linux, kernel-core ships /lib/modules/$(uname -r)/build as a symlink to
/usr/src/kernels/$(uname -r) even before kernel-devel is installed. Testing
``[ -L "$BUILD_DIR" ] || [ -d "$BUILD_DIR" ]`` treats that dangling symlink as a
valid build directory instead of failing.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = (
    Path(__file__).resolve().parents[1]
    / "devops"
    / "kernel-dev"
    / "scripts"
)
SETUP_SH = SCRIPTS_DIR / "setup.sh"
VERIFY_ENV_SH = SCRIPTS_DIR / "verify-env.sh"
INSTALL_DEPS_SH = SCRIPTS_DIR / "install-deps.sh"
CHECK_ENV_SH = SCRIPTS_DIR / "check-env.sh"

KERNEL_VER = "6.6.102-5.3.1.alnx4.x86_64"
REAL_TOOLS = ("grep", "cut", "head", "readlink", "ls", "wc", "mktemp", "cat", "rm")


def _write_exe(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


def _prepare_root(root: Path, build_state: str) -> Path:
    bindir = root / "bin"
    bindir.mkdir()

    _write_exe(
        bindir / "uname",
        f"""#!/bin/sh
case "$1" in
    -m) echo x86_64 ;;
    -r) echo {KERNEL_VER} ;;
    *)  echo unknown ;;
esac
""",
    )
    _write_exe(bindir / "yum", "#!/bin/sh\nexit 0\n")
    _write_exe(bindir / "sudo", '#!/bin/sh\nexec "$@"\n')
    _write_exe(
        bindir / "gcc",
        """#!/bin/sh
if [ "$1" = "-print-file-name=plugin" ]; then
    echo /nonexistent/plugin
    exit 0
fi
echo "gcc (GCC) 12.3.1"
""",
    )
    _write_exe(bindir / "cc", "#!/bin/sh\nexit 0\n")
    _write_exe(bindir / "rpm", "#!/bin/sh\necho 1.0\nexit 0\n")
    _write_exe(bindir / "kmod", "#!/bin/sh\necho 'kmod version 30'\n")
    _write_exe(
        bindir / "make",
        """#!/bin/sh
if [ "$1" = "--version" ]; then
    echo "GNU Make 4.3"
    exit 0
fi
: > test_module.ko
exit 0
""",
    )

    for tool in REAL_TOOLS:
        real = shutil.which(tool)
        if real:
            os.symlink(real, bindir / tool)

    etc = root / "etc"
    etc.mkdir()
    (etc / "os-release").write_text(
        'ID="alinux"\nPRETTY_NAME="Alibaba Cloud Linux 4"\n',
        encoding="utf-8",
    )

    headers = root / "usr" / "include" / "linux"
    headers.mkdir(parents=True)
    (headers / "version.h").write_text("#define LINUX_VERSION_CODE 1\n", encoding="utf-8")

    mod_dir = root / "lib" / "modules" / KERNEL_VER
    mod_dir.mkdir(parents=True)
    build_link = mod_dir / "build"
    if build_state == "dangling":
        build_link.symlink_to(root / "usr" / "src" / "kernels" / KERNEL_VER)
    elif build_state == "valid_symlink":
        target = root / "usr" / "src" / "kernels" / KERNEL_VER
        target.mkdir(parents=True)
        (target / "Makefile").write_text("all:\n\t@true\n", encoding="utf-8")
        (target / "Module.symvers").write_text("", encoding="utf-8")
        build_link.symlink_to(target)
    elif build_state == "missing":
        pass
    else:
        raise ValueError(f"unknown build_state: {build_state}")

    return bindir


def _run_redirected(
    script_path: Path,
    root: Path,
    bindir: Path,
    bash: str,
    *,
    fake_root: bool = False,
) -> subprocess.CompletedProcess[str]:
    source = script_path.read_text(encoding="utf-8")
    source = source.replace("/etc/os-release", str(root / "etc" / "os-release"))
    source = source.replace("/lib/modules/", str(root / "lib" / "modules") + os.sep)
    source = source.replace(
        "/usr/include/linux", str(root / "usr" / "include" / "linux")
    )
    if fake_root:
        source = source.replace('"$EUID" -ne 0', '"${TEST_FAKE_EUID:-$EUID}" -ne 0')
    target = root / f"under-test-{script_path.name}"
    target.write_text(source, encoding="utf-8")
    target.chmod(0o755)

    env = {
        "PATH": str(bindir),
        "HOME": str(root),
        "TMPDIR": str(root),
        "LC_ALL": "C",
        "TERM": "dumb",
    }
    if fake_root:
        env["TEST_FAKE_EUID"] = "0"

    return subprocess.run(
        [bash, str(target)],
        cwd=str(root),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=60,
    )


class TestKernelDevBuildDirSymlink(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bash = shutil.which("bash")
        if not cls.bash:
            raise unittest.SkipTest("bash not available")
        missing = [tool for tool in REAL_TOOLS if not shutil.which(tool)]
        if missing:
            raise unittest.SkipTest(f"missing host tools: {', '.join(missing)}")

    def test_setup_rejects_dangling_build_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bindir = _prepare_root(root, "dangling")
            proc = _run_redirected(SETUP_SH, root, bindir, self.bash)

        self.assertNotEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        self.assertNotIn("Setup Complete", proc.stdout)
        self.assertIn("broken symlink", proc.stdout.lower())

    def test_setup_accepts_valid_build_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bindir = _prepare_root(root, "valid_symlink")
            proc = _run_redirected(SETUP_SH, root, bindir, self.bash)

        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        self.assertIn("Setup Complete", proc.stdout)

    def test_verify_env_fails_on_dangling_build_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bindir = _prepare_root(root, "dangling")
            proc = _run_redirected(VERIFY_ENV_SH, root, bindir, self.bash)

        self.assertNotEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        self.assertNotIn("Build directory exists:", proc.stdout)
        self.assertIn("broken symlink", proc.stdout.lower())

    def test_verify_env_passes_on_valid_build_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bindir = _prepare_root(root, "valid_symlink")
            proc = _run_redirected(VERIFY_ENV_SH, root, bindir, self.bash)

        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        self.assertIn("Build directory exists:", proc.stdout)

    def test_install_deps_warns_on_dangling_build_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bindir = _prepare_root(root, "dangling")
            proc = _run_redirected(
                INSTALL_DEPS_SH, root, bindir, self.bash, fake_root=True
            )

        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        self.assertNotIn("Kernel build directory verified", proc.stdout)
        self.assertIn("broken symlink", proc.stdout.lower())

    def test_install_deps_verifies_valid_build_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bindir = _prepare_root(root, "valid_symlink")
            proc = _run_redirected(
                INSTALL_DEPS_SH, root, bindir, self.bash, fake_root=True
            )

        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        self.assertIn("Kernel build directory verified", proc.stdout)

    def test_check_env_fails_on_dangling_build_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bindir = _prepare_root(root, "dangling")
            proc = _run_redirected(CHECK_ENV_SH, root, bindir, self.bash)

        self.assertNotEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        self.assertNotIn("All dependencies are installed", proc.stdout)
        self.assertIn("broken symlink", proc.stdout.lower())

    def test_check_env_passes_on_valid_build_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bindir = _prepare_root(root, "valid_symlink")
            proc = _run_redirected(CHECK_ENV_SH, root, bindir, self.bash)

        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        self.assertIn("All dependencies are installed", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
