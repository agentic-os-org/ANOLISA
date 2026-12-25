#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for shared os-release parsing across kernel-dev scripts."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "devops" / "kernel-dev" / "scripts"
KERNEL_VER = "6.6.102-5.3.1.alnx4.x86_64"
REAL_TOOLS = ("dirname", "readlink", "mktemp", "cat", "rm", "grep", "cut", "head")


def _write_exec(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8", newline="\n")
    path.chmod(0o755)


def _run_script(bash: str, script_name: str, os_release_text: str) -> subprocess.CompletedProcess[str]:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        bindir = root / "bin"
        bindir.mkdir()
        plugin_dir = root / "gcc-plugin"
        plugin_dir.mkdir()
        stubs = {
            "uname": f'#!/bin/sh\n[ "$1" = "-m" ] && echo x86_64 || echo {KERNEL_VER}\n',
            "yum": "#!/bin/sh\nexit 0\n",
            "sudo": '#!/bin/sh\nexec "$@"\n',
            "rpm": '#!/bin/sh\necho "1.0.0"\nexit 0\n',
            "gcc": (
                "#!/bin/sh\n"
                f'[ "$1" = "-print-file-name=plugin" ] && {{ echo "{plugin_dir}"; exit 0; }}\n'
                'echo "gcc (GCC) 12.3.1"\n'
            ),
            "cc": "#!/bin/sh\nexit 0\n",
            "make": '#!/bin/sh\n[ "$1" = "--version" ] && { echo "GNU Make 4.3"; exit 0; }\necho m > test_module.ko\n',
            "kmod": '#!/bin/sh\necho "kmod version 28"\n',
            "git": '#!/bin/sh\necho "git version 2.43.0"\n',
            "ccache": '#!/bin/sh\necho "ccache version 4.9"\n',
        }
        for name, body in stubs.items():
            _write_exec(bindir / name, body)
        for tool in REAL_TOOLS:
            real = shutil.which(tool)
            if real and not (bindir / tool).exists():
                os.symlink(real, bindir / tool)

        (root / "os-release").write_bytes(os_release_text.encode("utf-8"))
        build_dir = root / "lib" / "modules" / KERNEL_VER / "build"
        build_dir.mkdir(parents=True)
        (build_dir / "Makefile").write_text("all:\n", encoding="utf-8", newline="\n")
        (build_dir / "Module.symvers").write_text("", encoding="utf-8", newline="\n")
        headers = root / "usr" / "include" / "linux"
        headers.mkdir(parents=True)
        (headers / "version.h").write_text("#define LINUX_VERSION_CODE 0\n", encoding="utf-8", newline="\n")
        shutil.copy(SCRIPTS_DIR / "packages.sh", root / "packages.sh")

        source = (SCRIPTS_DIR / script_name).read_text(encoding="utf-8")
        source = source.replace("/etc/os-release", str(root / "os-release"))
        source = source.replace("/lib/modules/", str(root / "lib" / "modules") + "/")
        source = source.replace("/usr/include/linux", str(headers))
        target = root / script_name
        _write_exec(target, source)
        env = {"PATH": str(bindir), "HOME": str(root), "TMPDIR": str(root), "LC_ALL": "C", "TERM": "dumb"}
        return subprocess.run(
            [bash, str(target)],
            cwd=str(root),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            timeout=30,
        )


@unittest.skipUnless(shutil.which("bash"), "requires bash")
class KernelDevOsReleaseFieldsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bash = shutil.which("bash") or "bash"

    def test_unquoted_single_quoted_and_crlf_pretty_name(self) -> None:
        cases = (
            ("unquoted", "ID=alinux\nPRETTY_NAME=AlibabaCloudLinux4\n", "AlibabaCloudLinux4"),
            ("single-quoted", "ID=alinux\nPRETTY_NAME='Alibaba Cloud Linux 4'\n", "Alibaba Cloud Linux 4"),
            ("indented-crlf", 'ID=alinux\r\n  PRETTY_NAME="Alibaba Cloud Linux 4"  \r\n', "Alibaba Cloud Linux 4"),
        )
        for label, content, expected in cases:
            for script in ("setup.sh", "check-env.sh", "verify-env.sh"):
                with self.subTest(case=label, script=script):
                    proc = _run_script(self.bash, script, content)
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    self.assertIn(expected, proc.stdout)
                    self.assertNotIn("PRETTY_NAME=", proc.stdout)
                    self.assertNotIn("\r", proc.stdout)

    def test_blank_or_cleared_pretty_name_falls_back_to_name_then_alinux4(self) -> None:
        cases = (
            ("whitespace-pretty", 'ID=alinux\nNAME="Alibaba Cloud Linux"\nPRETTY_NAME="   "\n', "Alibaba Cloud Linux"),
            ("empty-pretty", "ID=alinux\nNAME='Alibaba Cloud Linux'\nPRETTY_NAME=\"\"\n", "Alibaba Cloud Linux"),
            ("cleared-override", 'ID=alinux\nNAME=AlibabaCloudLinux\nPRETTY_NAME="Old Name"\nPRETTY_NAME=""\n', "AlibabaCloudLinux"),
            ("last-override", 'ID=alinux\nPRETTY_NAME="Old Name"\nPRETTY_NAME="New Alinux 4"\n', "New Alinux 4"),
            ("neither-field", 'ID=alinux\nNAME="  "\nPRETTY_NAME=""\n', "Alinux4"),
        )
        for label, content, expected in cases:
            for script in ("setup.sh", "check-env.sh", "verify-env.sh"):
                with self.subTest(case=label, script=script):
                    proc = _run_script(self.bash, script, content)
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    self.assertIn(expected, proc.stdout)
                    if label in ("cleared-override", "last-override"):
                        self.assertNotIn("Old Name", proc.stdout)

    def test_overridden_and_lowercase_identity_keys_are_not_alinux(self) -> None:
        cases = (
            ("overridden-id", 'ID=alinux\nID=ubuntu\nPRETTY_NAME="Ubuntu 24.04"\n'),
            ("cleared-id", 'ID=alinux\nID=\nNAME="Ubuntu"\n'),
            ("lowercase-key", 'id=alinux\nID=ubuntu\nPRETTY_NAME="Ubuntu 24.04"\n'),
        )
        for label, content in cases:
            with self.subTest(case=label, script="setup.sh"):
                proc = _run_script(self.bash, "setup.sh", content)
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn("Not Alinux4 system", proc.stdout)
                self.assertIn("Aborted: non-interactive input or EOF.", proc.stderr)
                self.assertNotIn("Step 3: Privilege Check", proc.stdout)
            for script in ("check-env.sh", "verify-env.sh"):
                with self.subTest(case=label, script=script):
                    proc = _run_script(self.bash, script, content)
                    self.assertIn("Not Alinux4 system", proc.stdout)

    def test_pretty_name_backslashes_stay_literal_in_setup_and_check_env(self) -> None:
        content = 'ID=alinux\nPRETTY_NAME="Alinux\\n4"\n'
        for script in ("setup.sh", "check-env.sh"):
            with self.subTest(script=script):
                proc = _run_script(self.bash, script, content)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn("Alinux\\n4", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
