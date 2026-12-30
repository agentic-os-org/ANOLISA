#!/usr/bin/env python3
"""Regression tests for caller make environment isolation in kernel-dev scripts.

packages.sh wraps make and rpmbuild so verify-env.sh and build-kernel.sh run
their internal builds with default make behavior even when the caller exports
MAKEFLAGS, GNUMAKEFLAGS, MFLAGS, MAKEFILES, MAKEOVERRIDES, MAKELEVEL or MAKE.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_kernel_dev_verify_env import REAL_TOOLS, build_env as _build_verify_env

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "devops" / "kernel-dev" / "scripts"
VERIFY_ENV_SH = SCRIPTS_DIR / "verify-env.sh"
BUILD_KERNEL_SH = SCRIPTS_DIR / "build-kernel.sh"
PACKAGES_SH = SCRIPTS_DIR / "packages.sh"

MAKE_ENV_VARS = (
    "MAKEFLAGS",
    "GNUMAKEFLAGS",
    "MFLAGS",
    "MAKEFILES",
    "MAKEOVERRIDES",
    "MAKELEVEL",
    "MAKE",
)


def _write_exec(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


def _write_make_logger(path: Path, name: str) -> None:
    fields = "|".join(f"{var}=%s" for var in MAKE_ENV_VARS)
    args = " ".join('"$' + var + '"' for var in MAKE_ENV_VARS)
    body = (
        "#!/bin/sh\n"
        f"printf '{name} %s|{fields}|TMPDIR=%s\\n' \"$*\" {args} \"$TMPDIR\" >> \"$MAKE_ENV_LOG\"\n"
        "exit 0\n"
    )
    _write_exec(path, body)


def _caller_env() -> dict[str, str]:
    return {
        "MAKEFLAGS": "-n",
        "GNUMAKEFLAGS": "-t",
        "MFLAGS": "-q",
        "MAKEFILES": "/nonexistent/extra.mk",
        "MAKEOVERRIDES": "foo=bar",
        "MAKELEVEL": "3",
        "MAKE": "/nonexistent/make",
    }


def _assert_clean_log(test: unittest.TestCase, log_path: Path, expected_lines: int) -> None:
    lines = log_path.read_text(encoding="utf-8").splitlines()
    test.assertEqual(len(lines), expected_lines, lines)
    for line in lines:
        for var in MAKE_ENV_VARS:
            test.assertIn(f"{var}=|", line)
        test.assertNotIn("/nonexistent", line)


def _assert_clean_verify_make_log(test: unittest.TestCase, log_path: Path) -> None:
    test.assertTrue(log_path.is_file(), f"missing make log: {log_path}")
    lines = log_path.read_text(encoding="utf-8").splitlines()
    test.assertGreaterEqual(len(lines), 2, lines)
    test.assertTrue(any(line.startswith("-s|") for line in lines), lines)
    for line in lines:
        for var in MAKE_ENV_VARS:
            test.assertIn(f"{var}=|", line)
        test.assertNotIn("/nonexistent", line)


def _write_verify_make_stub(path: Path, log_path: Path) -> None:
    fields = "|".join(f"{var}=%s" for var in MAKE_ENV_VARS)
    args = " ".join('"$' + var + '"' for var in MAKE_ENV_VARS)
    body = (
        "#!/bin/sh\n"
        f"printf '%s|{fields}|\\n' \"$*\" {args} >> {shlex.quote(str(log_path))}\n"
        'if [ "$1" = "--version" ]; then\n'
        '  echo "GNU Make 4.3"\n'
        "  exit 0\n"
        "fi\n"
        'for token in $MAKEFLAGS $GNUMAKEFLAGS $MFLAGS "$@"; do\n'
        '  case "$token" in\n'
        "    -n|--dry-run|-t|--touch|-q|--question|-v|--version|-h|--help) exit 0 ;;\n"
        "    -[!-]*)\n"
        "      case \"$token\" in\n"
        "        *[ntqvh]*) exit 0 ;;\n"
        "      esac\n"
        "      ;;\n"
        "  esac\n"
        "done\n"
        "echo module > test_module.ko\n"
        "exit 0\n"
    )
    _write_exec(path, body)


def _run_verify_env(
    root: Path, bash: str, extra_env: dict[str, str]
) -> tuple[subprocess.CompletedProcess[str], Path]:
    bindir = _build_verify_env(root, build_dir_mode="valid_symlink")
    make_log = root / "make-env.log"
    _write_verify_make_stub(bindir / "make", make_log)
    source = VERIFY_ENV_SH.read_text(encoding="utf-8")
    source = source.replace("/etc/os-release", str(root / "etc" / "os-release"))
    source = source.replace("/lib/modules/", str(root / "lib" / "modules") + os.sep)
    source = source.replace("/usr/include/linux", str(root / "usr" / "include" / "linux"))
    script = root / "verify-env-under-test.sh"
    script.write_text(source, encoding="utf-8")
    script.chmod(0o755)
    shutil.copy(PACKAGES_SH, root)

    env = {
        "PATH": str(bindir),
        "HOME": str(root),
        "TMPDIR": str(root),
        "LC_ALL": "C",
        "TERM": "dumb",
    }
    env.update(extra_env)
    proc = subprocess.run(
        [bash, str(script)],
        cwd=str(root),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=60,
    )
    return proc, make_log


@unittest.skipUnless(
    os.name == "posix" and shutil.which("bash"),
    "requires POSIX bash",
)
class TestVerifyEnvMakeEnvironment(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not VERIFY_ENV_SH.is_file():
            raise unittest.SkipTest(f"missing script: {VERIFY_ENV_SH}")
        missing = [tool for tool in REAL_TOOLS if not shutil.which(tool)]
        if missing:
            raise unittest.SkipTest(f"missing host tools: {', '.join(missing)}")
        cls.bash = shutil.which("bash") or "bash"

    def test_caller_make_environment_does_not_reach_test_module_build(self) -> None:
        cases = (
            ("MAKEFLAGS", "-n"),
            ("MAKEFLAGS", "--dry-run"),
            ("MAKEFLAGS", "-t"),
            ("MAKEFLAGS", "-q"),
            ("MAKEFLAGS", "-v"),
            ("MAKEFLAGS", "-h"),
            ("GNUMAKEFLAGS", "-n"),
            ("MFLAGS", "-n"),
            ("MAKEFILES", "/nonexistent/extra.mk"),
            ("MAKEOVERRIDES", "foo=bar"),
            ("MAKELEVEL", "3"),
            ("MAKE", "/nonexistent/make"),
        )
        for var, value in cases:
            with self.subTest(var=var, value=value), tempfile.TemporaryDirectory() as tmp:
                proc, make_log = _run_verify_env(Path(tmp).resolve(), self.bash, {var: value})
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn("Test module compiled successfully", proc.stdout)
                self.assertNotIn("Test module compilation produced no output", proc.stdout)
                _assert_clean_verify_make_log(self, make_log)

    def test_normal_environment_still_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc, make_log = _run_verify_env(Path(tmp).resolve(), self.bash, {})
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("Test module compiled successfully", proc.stdout)
            _assert_clean_verify_make_log(self, make_log)


@unittest.skipUnless(
    os.name == "posix" and shutil.which("bash"),
    "requires POSIX bash",
)
class TestBuildKernelMakeEnvironment(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not BUILD_KERNEL_SH.is_file():
            raise unittest.SkipTest(f"missing script: {BUILD_KERNEL_SH}")
        cls.bash = shutil.which("bash") or "bash"

    def _run_bash(self, body: str, extra_env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env.update(extra_env)
        return subprocess.run(
            [self.bash, "-c", body],
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )

    def _prepare_bin(self, tmp: Path) -> tuple[Path, Path]:
        bindir = tmp / "bin"
        bindir.mkdir()
        log = tmp / "calls.log"
        _write_make_logger(bindir / "make", "make")
        _write_make_logger(bindir / "rpmbuild", "rpmbuild")
        _write_make_logger(bindir / "sudo", "sudo")
        _write_exec(bindir / "grub2-mkconfig", "#!/bin/sh\nexit 0\n")
        return bindir, log

    def test_build_upstream_clears_caller_make_environment(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            bindir, log = self._prepare_bin(tmp)
            body = f"""
set -eo pipefail
export MAKE_ENV_LOG="{log}"
export PATH="{bindir}:$PATH"
source "{BUILD_KERNEL_SH}"
WORK_DIR="{tmp}/work"
LOG_FILE="{tmp}/build.log"
KERNEL_VERSION="6.13.4"
PARALLEL_JOBS="2"
CONFIG_TYPE="defconfig"
IMAGE_TARGET="bzImage"
IMAGE_PATH="arch/x86/boot/bzImage"
mkdir -p "$WORK_DIR/linux-6.13.4"
printf 'all:\\n\\t@true\\n' > "$WORK_DIR/linux-6.13.4/Makefile"
printf 'tarball' > "$WORK_DIR/linux-6.13.4.tar.xz"
build_upstream
printf 'caller MAKEFLAGS=%s\\n' "$MAKEFLAGS"
"""
            proc = self._run_bash(body, {**_caller_env(), "TMPDIR": str(tmp)})
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            _assert_clean_log(self, log, 3)
            self.assertIn(f"TMPDIR={tmp}", log.read_text(encoding="utf-8"))
            self.assertIn("caller MAKEFLAGS=-n", proc.stdout)

    def test_build_srpm_clears_caller_make_environment_for_rpmbuild(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            bindir, log = self._prepare_bin(tmp)
            body = f"""
set -eo pipefail
export MAKE_ENV_LOG="{log}"
export PATH="{bindir}:$PATH"
source "{BUILD_KERNEL_SH}"
OUTPUT_DIR="{tmp}/rpmbuild"
LOG_FILE="{tmp}/srpm.log"
KERNEL_VERSION="6.6.102-5.2.alnx4"
PARALLEL_JOBS="2"
mkdir -p "$OUTPUT_DIR/SRPMS" "$OUTPUT_DIR/SPECS"
printf 'srpm' > "$OUTPUT_DIR/SRPMS/kernel-6.6.102-5.2.alnx4.src.rpm"
rpm() {{
    case "$1" in
        -qp) echo "kernel-6.6.102-5.2.alnx4:1" ;;
        -qpl) echo kernel.spec ;;
        -ivh) return 0 ;;
        *) return 9 ;;
    esac
}}
build_srpm
"""
            proc = self._run_bash(body, {**_caller_env(), "TMPDIR": str(tmp)})
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            _assert_clean_log(self, log, 2)

    def test_install_kernel_clears_caller_make_environment(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            bindir, log = self._prepare_bin(tmp)
            body = f"""
set -eo pipefail
export MAKE_ENV_LOG="{log}"
export PATH="{bindir}:$PATH"
source "{BUILD_KERNEL_SH}"
WORK_DIR="{tmp}/work"
LOG_FILE="{tmp}/install.log"
SUDO_CMD="sudo"
mkdir -p "$WORK_DIR/linux-6.13.4"
install_kernel "upstream" "6.13.4"
"""
            proc = self._run_bash(body, {**_caller_env(), "TMPDIR": str(tmp)})
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            _assert_clean_log(self, log, 3)

    def test_install_kernel_without_sudo_clears_caller_make_environment(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            bindir, log = self._prepare_bin(tmp)
            body = f"""
set -eo pipefail
export MAKE_ENV_LOG="{log}"
export PATH="{bindir}:$PATH"
source "{BUILD_KERNEL_SH}"
WORK_DIR="{tmp}/work"
LOG_FILE="{tmp}/install.log"
SUDO_CMD=""
mkdir -p "$WORK_DIR/linux-6.13.4"
install_kernel "upstream" "6.13.4"
"""
            proc = self._run_bash(body, {**_caller_env(), "TMPDIR": str(tmp)})
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            _assert_clean_log(self, log, 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
