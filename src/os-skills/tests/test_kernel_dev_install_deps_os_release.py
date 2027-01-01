#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""OS_RELEASE_FILE override tests for kernel-dev install-deps.sh."""

from __future__ import annotations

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
ALINUX_RELEASE = 'NAME="Alibaba Cloud Linux"\nID="alinux"\nVERSION_ID="4.0"\n'
ALMALINUX_RELEASE = 'NAME="AlmaLinux"\nID="almalinux"\nVERSION_ID="9.5"\n'


class TestInstallDepsOsReleaseOverride(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not INSTALL_DEPS_SH.is_file():
            raise unittest.SkipTest(f"missing script: {INSTALL_DEPS_SH}")
        cls.bash = shutil.which("bash")
        if not cls.bash:
            raise unittest.SkipTest("bash not available")

    def _run(
        self,
        root: Path,
        *,
        host_release: str,
        override_release: str | None,
    ) -> subprocess.CompletedProcess[str]:
        bindir = root / "bin"
        bindir.mkdir()
        stubs = {
            "uname": (
                "#!/bin/sh\n"
                'case "$1" in\n'
                "  -m) echo x86_64 ;;\n"
                f"  -r) echo {KERNEL_VER} ;;\n"
                "  *)  echo Linux ;;\n"
                "esac\n"
            ),
            "yum": "#!/bin/sh\nexit 0\n",
        }
        for name, body in stubs.items():
            stub = bindir / name
            stub.write_text(body, encoding="utf-8")
            stub.chmod(0o755)
        for tool in ("grep", "dirname"):
            real = shutil.which(tool)
            if real:
                os.symlink(real, bindir / tool)

        etc = root / "etc"
        etc.mkdir()
        host_file = etc / "host-os-release"
        host_file.write_text(host_release, encoding="utf-8")
        override_file = etc / "override-os-release"
        if override_release is not None:
            override_file.write_text(override_release, encoding="utf-8")

        build_dir = root / "lib" / "modules" / KERNEL_VER / "build"
        build_dir.mkdir(parents=True)
        (build_dir / "Makefile").write_text("all:\n", encoding="utf-8")

        scripts = root / "scripts"
        scripts.mkdir()
        shutil.copy(INSTALL_DEPS_SH.with_name("packages.sh"), scripts)
        source = INSTALL_DEPS_SH.read_text(encoding="utf-8")
        source = source.replace('[ "$EUID" -ne 0 ]', "false")
        source = source.replace("/etc/os-release", str(host_file))
        source = source.replace("/lib/modules/", str(root / "lib" / "modules") + os.sep)
        script = scripts / "install-deps.sh"
        script.write_text(source, encoding="utf-8")
        script.chmod(0o755)

        env = {
            "PATH": str(bindir),
            "HOME": str(root),
            "TMPDIR": str(root),
            "LC_ALL": "C",
            "TERM": "dumb",
        }
        if override_release is not None:
            env["OS_RELEASE_FILE"] = str(override_file)
        return subprocess.run(
            [self.bash, "./scripts/install-deps.sh"],
            cwd=str(root),
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )

    def test_override_selects_release_file_in_both_directions(self) -> None:
        for host, override, warns in (
            (ALMALINUX_RELEASE, ALINUX_RELEASE, False),
            (ALINUX_RELEASE, ALMALINUX_RELEASE, True),
        ):
            with self.subTest(host=host.splitlines()[1], override=override.splitlines()[1]):
                with tempfile.TemporaryDirectory() as tmp:
                    proc = self._run(
                        Path(tmp).resolve(),
                        host_release=host,
                        override_release=override,
                    )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn("Kernel build directory verified", proc.stdout)
                self.assertEqual(
                    "Not an Alinux4 system" in proc.stdout, warns, proc.stdout
                )

    def test_default_release_file_used_when_override_unset(self) -> None:
        for host, warns in ((ALMALINUX_RELEASE, True), (ALINUX_RELEASE, False)):
            with self.subTest(host=host.splitlines()[1]):
                with tempfile.TemporaryDirectory() as tmp:
                    proc = self._run(
                        Path(tmp).resolve(),
                        host_release=host,
                        override_release=None,
                    )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn("Kernel build directory verified", proc.stdout)
                self.assertEqual(
                    "Not an Alinux4 system" in proc.stdout, warns, proc.stdout
                )


if __name__ == "__main__":
    unittest.main()
