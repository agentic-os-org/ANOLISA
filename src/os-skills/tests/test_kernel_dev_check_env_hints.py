"""Regression tests for check-env.sh install hints.

When the kernel development package and the build directory are both missing,
check-env.sh used to print the same package in two separate install commands.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPTS = (
    Path(__file__).resolve().parents[1]
    / "devops"
    / "kernel-dev"
    / "scripts"
)
CHECK_ENV = SCRIPTS / "check-env.sh"
PACKAGES = SCRIPTS / "packages.sh"
BASH = shutil.which("bash")
KERNEL_VER = "9.9.9-fake"
REAL_TOOLS = ("dirname", "grep", "cut", "head", "readlink")


def _bash_path(path):
    resolved = Path(path).resolve()
    if os.name == "nt":
        text = resolved.as_posix()
        return "/" + text[0].lower() + text[2:]
    return str(resolved)


def _write_exe(path, body):
    path.write_text(body, encoding="utf-8", newline="\n")
    path.chmod(0o755)


class CheckEnvInstallHintTests(unittest.TestCase):
    def setUp(self):
        if not BASH:
            self.skipTest("requires bash")
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.bin = self.root / "bin"
        self.modules = self.root / "lib" / "modules" / KERNEL_VER
        self.modules.mkdir(parents=True)
        shutil.copy(PACKAGES, self.root / "packages.sh")

    def _write_stub(self, name, body):
        _write_exe(self.bin / name, body)

    def _prepare_bin(self):
        if self.bin.exists():
            shutil.rmtree(self.bin)
        self.bin.mkdir()
        if os.name != "nt":
            for tool in REAL_TOOLS:
                real = shutil.which(tool)
                if real:
                    (self.bin / tool).symlink_to(real)
        self._write_stub(
            "uname",
            "#!/bin/sh\ncase \"$1\" in\n"
            "  -m) echo x86_64 ;;\n"
            "  -r) echo %s ;;\n"
            "esac\n" % KERNEL_VER,
        )
        self._write_stub("gcc", "#!/bin/sh\necho 'gcc (GCC) 12.3.1'\n")

    def _run(self, *, apt=False, rpm_missing=(), dpkg_missing=(),
             build_dir=True, makefile=True, dnf=True):
        self._prepare_bin()
        build = self.modules / "build"
        if build.exists():
            shutil.rmtree(build)
        if build_dir:
            build.mkdir()
            if makefile:
                (build / "Makefile").write_text("all:\n", encoding="utf-8")

        if apt:
            missing = " ".join(dpkg_missing)
            self._write_stub(
                "dpkg-query",
                "#!/bin/sh\nfor arg in \"$@\"; do\n"
                "    case \" %s \" in\n"
                "        *\" $arg \"*) exit 1 ;;\n"
                "    esac\n"
                "done\n"
                "echo 'amd64 ok installed'\n" % missing,
            )
            self._write_stub(
                "dpkg",
                "#!/bin/sh\n[ \"$1\" = --print-architecture ] && echo amd64\n",
            )
            self._write_stub("apt-get", "#!/bin/sh\nexit 0\n")
        else:
            missing = " ".join(rpm_missing)
            self._write_stub(
                "rpm",
                "#!/bin/sh\nfor arg in \"$@\"; do\n"
                "    case \" %s \" in\n"
                "        *\" $arg \"*) exit 1 ;;\n"
                "    esac\n"
                "done\n"
                "echo 1.0\n" % missing,
            )
            if dnf:
                self._write_stub("dnf", "#!/bin/sh\nexit 0\n")

        text = CHECK_ENV.read_text(encoding="utf-8")
        build_path = _bash_path(self.root) + "/lib/modules/$KERNEL_VER/build"
        text = text.replace(
            'BUILD_DIR="/lib/modules/$KERNEL_VER/build"',
            'BUILD_DIR="%s"' % build_path,
        )
        script = self.root / "check-env.sh"
        _write_exe(script, text)

        path = _bash_path(self.bin)
        if os.name == "nt":
            path += ":/usr/bin"
        env = {"PATH": path, "LC_ALL": "C", "TERM": "dumb"}
        return subprocess.run(
            [BASH, _bash_path(script)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )

    @staticmethod
    def _install_lines(output):
        return [
            line.strip()
            for line in output.splitlines()
            if line.strip().startswith("sudo ")
        ]

    def test_rpm_missing_kernel_devel_and_build_dir_lists_package_once(self):
        proc = self._run(
            rpm_missing=("kernel-devel-%s" % KERNEL_VER,),
            build_dir=False,
        )
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, output)
        self.assertEqual(
            self._install_lines(proc.stdout),
            ["sudo dnf install -y kernel-devel-%s" % KERNEL_VER],
            output,
        )
        self.assertIn("the build directory", proc.stdout)
        self.assertIn(
            "(created by installing kernel-devel-%s)" % KERNEL_VER,
            proc.stdout,
        )

    def test_apt_missing_linux_headers_and_build_dir_lists_package_once(self):
        proc = self._run(
            apt=True,
            dpkg_missing=("linux-headers-%s" % KERNEL_VER,),
            build_dir=False,
        )
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, output)
        self.assertEqual(
            self._install_lines(proc.stdout),
            ["sudo apt-get install -y linux-headers-%s" % KERNEL_VER],
            output,
        )
        self.assertIn("the build directory", proc.stdout)

    def test_rpm_installed_kernel_devel_with_missing_build_dir_still_suggests_package(self):
        proc = self._run(build_dir=False)
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, output)
        self.assertEqual(
            self._install_lines(proc.stdout),
            ["sudo dnf install -y kernel-devel-%s" % KERNEL_VER],
            output,
        )

    def test_apt_installed_headers_with_missing_build_dir_still_suggests_package(self):
        proc = self._run(apt=True, build_dir=False)
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, output)
        self.assertEqual(
            self._install_lines(proc.stdout),
            ["sudo apt-get install -y linux-headers-%s" % KERNEL_VER],
            output,
        )

    def test_rpm_missing_package_and_build_dir_keep_separate_commands(self):
        proc = self._run(rpm_missing=("gcc",), build_dir=False)
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, output)
        self.assertEqual(
            self._install_lines(proc.stdout),
            [
                "sudo dnf install -y gcc",
                "sudo dnf install -y kernel-devel-%s" % KERNEL_VER,
            ],
            output,
        )

    def test_rpm_missing_kernel_devel_with_existing_build_dir_lists_package_once(self):
        proc = self._run(
            rpm_missing=("kernel-devel-%s" % KERNEL_VER,),
            build_dir=True,
        )
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, output)
        self.assertEqual(
            self._install_lines(proc.stdout),
            ["sudo dnf install -y kernel-devel-%s" % KERNEL_VER],
            output,
        )

    def test_rpm_missing_kernel_devel_and_other_package_lists_each_once(self):
        proc = self._run(
            rpm_missing=("gcc", "kernel-devel-%s" % KERNEL_VER),
            build_dir=False,
        )
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, output)
        self.assertEqual(
            self._install_lines(proc.stdout),
            ["sudo dnf install -y gcc kernel-devel-%s" % KERNEL_VER],
            output,
        )

    def test_healthy_hosts_have_no_install_hint(self):
        cases = (("rpm", {}), ("apt", {"apt": True}))
        for label, kwargs in cases:
            with self.subTest(label=label):
                proc = self._run(**kwargs)
                output = proc.stdout + proc.stderr
                self.assertEqual(proc.returncode, 0, output)
                self.assertIn("All dependencies are installed!", proc.stdout)
                self.assertEqual(self._install_lines(proc.stdout), [], output)


if __name__ == "__main__":
    unittest.main(verbosity=2)
