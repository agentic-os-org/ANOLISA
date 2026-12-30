"""Exercise the shipped Bash entry points without host packages or a kernel tree."""

import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[1] / "devops" / "kernel-dev"
CHECK = "scripts/check-env.sh"
SETUP = "scripts/setup.sh"
FILTER = "examples/dmesg_filter.sh"

# Keep a packages.sh test double beside disposable copies of the scripts so
# their real source paths work without touching the host package manager.
PACKAGES = r"""
require_kernel_release() { echo 6.12.9; }
is_valid_kernel_ver() { [[ -n $1 ]]; }
detect_package_query_manager() { echo dnf; }
detect_package_manager() { echo dnf; }
set_package_lists() { COMMON_PACKAGES=(gcc make); KERNEL_PACKAGES=(kernel-devel); }
is_alinux_os_release() { return 0; }
read_alinux_os_name() { echo Alinux; }
read_os_release_field() { echo alinux; }
contains_control_char() { [[ $1 =~ [[:cntrl:]] ]]; }
contains_package() { local pkg=$1; shift; for p; do [[ $p != "$pkg" ]] || return 0; done; return 1; }
version_line() { "$1" --version; }
gcc_meets_minimum() { [[ $1 == 'gcc 12.2' ]]; }
update_package_index() { :; }
install_packages() { : > "$TEST_ROOT/installed"; }
"""


@unittest.skipUnless(shutil.which("bash"), "requires bash")
class KernelDevScriptValidationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._cwd = os.getcwd()
        os.chdir(self._tmp.name)
        for name in ("scripts", "examples", "bin", "headers"):
            Path(name).mkdir()
        Path("headers/Makefile").touch()
        Path("scripts/packages.sh").write_bytes(PACKAGES.encode())
        self.stub("uname", "echo x86_64")
        self.stub("rpm", "echo 1.0")
        self.stub("gcc", "echo 'gcc 12.2'")
        self.stub("make", "echo 'GNU Make 4.4'")
        self.stub("kmod", "echo 'kmod version 31'")
        self.stub("nproc", "echo 2")
        self.stub("getconf", "echo 3")
        self.stub("ps", "exit 0")
        self.stub("curl", "echo linux-6.12.9.tar.xz")
        self.stub("sudo", 'exec "$@"')
        for name in ("wget", "tar", "yumdownloader", "rpmbuild", "grub2-mkconfig",
                     "grub-mkconfig", "update-grub", "dmesg"):
            self.stub(name, "exit 97")

    def tearDown(self):
        os.chdir(self._cwd)
        self._tmp.cleanup()
        if os.name == "nt":
            # The Bash launcher can briefly retain a handle to its cwd.
            time.sleep(0.05)

    def stub(self, name, body):
        path = Path("bin", name)
        path.write_bytes(f"#!/bin/bash\n{body}\n".encode())
        path.chmod(0o755)

    def run_script(self, script, *args, isolated=False, **overrides):
        Path(script).write_bytes((ROOT / script).read_bytes())
        env = dict(LC_ALL="C", KERNEL_BUILD_DIR="headers", OS_RELEASE_FILE="os-release",
                   WORK_DIR="work", OUTPUT_DIR="rpm", LOG_FILE="build.log", BOOT_CONFIG_DIR="boot")
        env.update(overrides)
        path = 'PATH="$PWD/bin"' if isolated else 'PATH="$PWD/bin:/usr/bin:/bin"'
        # Pass one LF-only command through stdin. Some Windows Bash launchers
        # consume the arguments following -c or discard custom environment keys.
        command = shlex.join([*(f"{k}={v}" for k, v in env.items()), "/bin/bash", "--", script, *args])
        result = subprocess.run(
            ["bash", "--noprofile", "--norc", "-s"],
            input=f'exec /usr/bin/env -i TEST_ROOT="$PWD" {path} {command}\n'.encode(),
            capture_output=True, timeout=20,
        )
        result.stdout = result.stdout.decode(errors="replace")
        result.stderr = result.stderr.decode(errors="replace")
        return result

    def test_check_missing_gcc_despite_installed_package(self):
        Path("bin/gcc").unlink()
        self.stub("dirname", "echo scripts")
        self.stub("readlink", "exit 1")
        result = self.run_script(CHECK, isolated=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("gcc not found", result.stdout.split("Summary")[-1])
        self.assertNotIn("All dependencies are installed", result.stdout)

    def test_setup_rejects_bad_directory_before_install(self):
        result = self.run_script(SETUP, KERNEL_BUILD_DIR="bad\tpath")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("control characters", result.stderr)
        self.assertFalse(Path("installed").exists())

    def test_filter_empty_message_is_literal(self):
        for message in ("-n", "-e", "-En"):
            with self.subTest(message=message):
                self.stub("dmesg", "echo unrelated")
                result = self.run_script(FILTER, "demo", "2", message)
                self.assertEqual(result.returncode, 0)
                self.assertEqual(result.stdout, message + "\n")

    def test_filter_equivalent_module_spellings_and_limit(self):
        self.stub("dmesg", """printf '%s\\n' 'old: foo_bar_baz' 'FOO-BAR-BAZ: one' \
'foo_bar-baz: two' 'other_foo_bar_baz' 'foo_bar_baz-extra'""")
        result = self.run_script(FILTER, "foo_bar_baz", "2", "empty")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "FOO-BAR-BAZ: one\nfoo_bar-baz: two\n")
