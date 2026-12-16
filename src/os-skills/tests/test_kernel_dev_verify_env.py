#!/usr/bin/env python3
"""Regression tests for kernel-dev verify-env.sh build-directory checks.

Drives a path-redirected copy of verify-env.sh under a hermetic mock PATH
(stubbed uname/rpm/gcc/cc/make/kmod/git/ccache, redirected /etc/os-release,
/lib/modules/, and /usr/include/linux) so symlink and directory validation is
tested without host privileges or kernel-devel packages.
"""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

VERIFY_ENV_SH = (
    Path(__file__).resolve().parents[1]
    / "devops"
    / "kernel-dev"
    / "scripts"
    / "verify-env.sh"
)

KERNEL_VER = "6.6.102-5.3.1.alnx4.x86_64"
REAL_TOOLS = ("grep", "cut", "head", "readlink", "ls", "wc", "mktemp", "cat", "rm")


def build_env(root: Path, *, build_dir_mode: str) -> Path:
    bindir = root / "bin"
    bindir.mkdir()

    gcc_plugin_dir = root / "gcc-plugin"
    gcc_plugin_dir.mkdir()

    stubs = {
        "uname": (
            "#!/bin/sh\n"
            'case "$1" in\n'
            "  -m) echo x86_64 ;;\n"
            f"  -r) echo {KERNEL_VER} ;;\n"
            "  *)  echo Linux ;;\n"
            "esac\n"
        ),
        "rpm": (
            "#!/bin/sh\n"
            'echo "1.0.0"\n'
            "exit 0\n"
        ),
        "gcc": (
            "#!/bin/sh\n"
            'if [ "$1" = "-print-file-name=plugin" ]; then\n'
            f'  echo "{gcc_plugin_dir}"\n'
            "  exit 0\n"
            "fi\n"
            'echo "gcc (GCC) 12.3.1"\n'
        ),
        "cc": "#!/bin/sh\nexit 0\n",
        "make": (
            "#!/bin/sh\n"
            'if [ "$1" = "--version" ]; then\n'
            '  echo "GNU Make 4.3"\n'
            "  exit 0\n"
            "fi\n"
            ": > test_module.ko\n"
            "exit 0\n"
        ),
        "kmod": '#!/bin/sh\necho "kmod version 28"\n',
        "git": '#!/bin/sh\necho "git version 2.43.0"\n',
        "ccache": '#!/bin/sh\necho "ccache version 4.9"\n',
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
        'NAME="Alibaba Cloud Linux"\n'
        'ID="alinux"\n'
        'PRETTY_NAME="Alibaba Cloud Linux (alinux) 4.0"\n'
        'VERSION_ID="4.0"\n',
        encoding="utf-8",
    )

    headers = root / "usr" / "include" / "linux"
    headers.mkdir(parents=True)
    (headers / "version.h").write_text("#define LINUX_VERSION_CODE 0\n", encoding="utf-8")

    build_dir = root / "lib" / "modules" / KERNEL_VER / "build"
    build_dir.parent.mkdir(parents=True)
    if build_dir_mode == "valid_symlink":
        target = root / "usr" / "src" / "kernels" / KERNEL_VER
        target.mkdir(parents=True)
        (target / "Makefile").write_text("# stub kbuild\n", encoding="utf-8")
        (target / "Module.symvers").write_text("", encoding="utf-8")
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

    return bindir


def run_verify_env(
    root: Path, bash: str, *, build_dir_mode: str
) -> subprocess.CompletedProcess[str]:
    bindir = build_env(root, build_dir_mode=build_dir_mode)
    source = VERIFY_ENV_SH.read_text(encoding="utf-8")
    source = source.replace("/etc/os-release", str(root / "etc" / "os-release"))
    source = source.replace("/lib/modules/", str(root / "lib" / "modules") + os.sep)
    source = source.replace(
        "/usr/include/linux", str(root / "usr" / "include" / "linux")
    )
    script = root / "verify-env-under-test.sh"
    script.write_text(source, encoding="utf-8")
    script.chmod(0o755)

    env = {
        "PATH": str(bindir),
        "HOME": str(root),
        "TMPDIR": str(root),
        "LC_ALL": "C",
        "TERM": "dumb",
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


class TestKernelDevVerifyEnv(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not VERIFY_ENV_SH.is_file():
            raise unittest.SkipTest(f"missing script: {VERIFY_ENV_SH}")
        missing = [t for t in REAL_TOOLS if not shutil.which(t)]
        if missing:
            raise unittest.SkipTest(f"missing host tools: {', '.join(missing)}")
        cls.bash = shutil.which("bash")
        if not cls.bash:
            raise unittest.SkipTest("bash not available")

    def test_valid_build_symlink_passes_verification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proc = run_verify_env(root, self.bash, build_dir_mode="valid_symlink")

        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("Build directory exists:", proc.stdout)
        self.assertIn("Kbuild Makefile exists", proc.stdout)
        self.assertIn("Environment is ready for kernel development", proc.stdout)

    def test_dangling_build_symlink_does_not_report_build_dir_exists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proc = run_verify_env(root, self.bash, build_dir_mode="dangling_symlink")

        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertNotIn("Build directory exists:", proc.stdout)
        self.assertIn("Build directory symlink is broken:", proc.stdout)

    def test_symlink_to_regular_file_does_not_report_build_dir_exists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proc = run_verify_env(root, self.bash, build_dir_mode="symlink_to_file")

        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertNotIn("Build directory exists:", proc.stdout)
        self.assertIn("Build directory is not a directory:", proc.stdout)

    def test_empty_build_dir_still_reports_missing_makefile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proc = run_verify_env(root, self.bash, build_dir_mode="empty_dir")

        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("Build directory exists:", proc.stdout)
        self.assertIn("Kbuild Makefile missing", proc.stdout)

    def test_missing_build_dir_fails_verification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proc = run_verify_env(root, self.bash, build_dir_mode="missing")

        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertNotIn("Build directory exists:", proc.stdout)
        self.assertIn("Build directory not found:", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
