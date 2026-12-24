#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for make environment isolation in verify-env.sh."""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

VERIFY_ENV_SH = (
    Path(__file__).resolve().parents[1]
    / "devops"
    / "kernel-dev"
    / "scripts"
    / "verify-env.sh"
)
KERNEL_VER = "6.6.102-5.3.1.alnx4.x86_64"
MAKE_ENV_VARS = (
    "MAKEFLAGS",
    "MFLAGS",
    "GNUMAKEFLAGS",
    "MAKEFILES",
    "MAKEOVERRIDES",
    "MAKELEVEL",
    "MAKE",
)


def _write_exec(path, body):
    path.write_text(body, encoding="utf-8", newline="\n")
    path.chmod(0o755)


def build_fixture(root):
    bindir = root / "bin"
    bindir.mkdir()
    plugin_dir = root / "gcc-plugin"
    plugin_dir.mkdir()
    record_file = root / "make-env.txt"
    stubs = {
        "uname": '#!/bin/sh\ncase "$1" in\n-m) echo x86_64 ;;\n-r) echo %s ;;\n*) echo Linux ;;\nesac\n' % KERNEL_VER,
        "rpm": '#!/bin/sh\necho "1.0.0"\nexit 0\n',
        "gcc": '#!/bin/sh\n[ "$1" = "-print-file-name=plugin" ] && { echo "%s"; exit 0; }\necho "gcc (GCC) 12.3.1"\n' % plugin_dir.as_posix(),
        "cc": "#!/bin/sh\nexit 0\n",
        "make": (
            '#!/bin/sh\n[ "$1" = "--version" ] && { echo "GNU Make 4.3"; exit 0; }\n'
            'printf "%s\\n" "${MAKEFLAGS-}" "${MFLAGS-}" "${GNUMAKEFLAGS-}" '
            '"${MAKEFILES-}" "${MAKEOVERRIDES-}" "${MAKELEVEL-}" "${MAKE-}" > "$RECORD_FILE"\n'
            'case "${MAKEFLAGS-}" in -n|--dry-run|-t|--touch|-q|--question|-v|--version|-h|--help) exit 0 ;; esac\n'
            'case "${GNUMAKEFLAGS-}" in -n|--dry-run|-t|--touch|-q|--question|-v|--version|-h|--help) exit 0 ;; esac\n'
            "echo module > test_module.ko\nexit 0\n"
        ),
        "kmod": '#!/bin/sh\necho "kmod version 28"\n',
        "git": '#!/bin/sh\necho "git version 2.43.0"\n',
        "ccache": '#!/bin/sh\necho "ccache version 4.9"\n',
    }
    for name, body in stubs.items():
        _write_exec(bindir / name, body)
    etc = root / "etc"
    etc.mkdir()
    (etc / "os-release").write_text(
        'NAME="Alibaba Cloud Linux"\nID="alinux"\n'
        'PRETTY_NAME="Alibaba Cloud Linux 4.0.6 (OpenAnolis Edition)"\nVERSION_ID="4"\n',
        encoding="utf-8",
    )
    headers = root / "usr" / "include" / "linux"
    headers.mkdir(parents=True)
    (headers / "version.h").write_text("#define LINUX_VERSION_CODE 0\n", encoding="utf-8")
    build_dir = root / "lib" / "modules" / KERNEL_VER / "build"
    build_dir.mkdir(parents=True)
    (build_dir / "Makefile").write_text("# stub kbuild\n", encoding="utf-8")
    (build_dir / "Module.symvers").write_text("", encoding="utf-8")
    source = VERIFY_ENV_SH.read_text(encoding="utf-8")
    source = source.replace("/etc/os-release", (etc / "os-release").as_posix())
    source = source.replace("/lib/modules/", (root / "lib" / "modules").as_posix() + "/")
    source = source.replace("/usr/include/linux", headers.as_posix())
    script = root / "verify-env-under-test.sh"
    script.write_text(source, encoding="utf-8", newline="\n")
    script.chmod(0o755)
    return bindir, script, record_file


def run_verify(root, bash, extra_env=None):
    bindir, script, record_file = build_fixture(root)
    env = {
        "PATH": bindir.as_posix() + ":/usr/bin:/bin",
        "HOME": root.as_posix(),
        "TMPDIR": root.as_posix(),
        "LC_ALL": "C",
        "TERM": "dumb",
        "RECORD_FILE": record_file.as_posix(),
    }
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(
        [bash, script.as_posix()],
        cwd=root.as_posix(),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        universal_newlines=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    return proc, record_file.read_text(encoding="utf-8").splitlines()


class TestVerifyEnvMakeEnvironment(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not VERIFY_ENV_SH.is_file():
            raise unittest.SkipTest("missing script: %s" % VERIFY_ENV_SH)
        cls.bash = shutil.which("bash")
        if not cls.bash:
            raise unittest.SkipTest("bash not available")

    def test_probe_build_ignores_caller_make_environment(self):
        cases = (
            {"MAKEFLAGS": "-n"},
            {"MAKEFLAGS": "--dry-run"},
            {"MAKEFLAGS": "-t"},
            {"MAKEFLAGS": "-q"},
            {"MAKEFLAGS": "-v"},
            {"MAKEFLAGS": "-h"},
            {"GNUMAKEFLAGS": "-n"},
            {"MFLAGS": "-n"},
            {"MAKEFILES": "/nonexistent/extra.mk"},
            {"MAKEOVERRIDES": "KERNEL_DIR=/nonexistent"},
            {"MAKELEVEL": "3"},
            {"MAKE": "/nonexistent/make"},
        )
        for extra_env in cases:
            with self.subTest(env=extra_env), tempfile.TemporaryDirectory() as tmp:
                proc, recorded = run_verify(Path(tmp).resolve(), self.bash, extra_env)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn("Test module compiled successfully", proc.stdout)
                self.assertIn("Environment is ready for kernel development", proc.stdout)
                self.assertEqual(recorded, [""] * len(MAKE_ENV_VARS), recorded)

    def test_probe_build_runs_without_make_environment(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc, recorded = run_verify(Path(tmp).resolve(), self.bash)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("Test module compiled successfully", proc.stdout)
        self.assertEqual(recorded, [""] * len(MAKE_ENV_VARS), recorded)

    def test_parallel_make_flags_are_cleared_for_probe_build(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc, recorded = run_verify(Path(tmp).resolve(), self.bash, {"MAKEFLAGS": "-j4"})
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("Test module compiled successfully", proc.stdout)
        self.assertEqual(recorded, [""] * len(MAKE_ENV_VARS), recorded)


if __name__ == "__main__":
    unittest.main(verbosity=2)
