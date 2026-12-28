# SPDX-License-Identifier: Apache-2.0
"""Verify install-hermes maps Linux derivative distros to their package manager family."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"
BASH = shutil.which("bash") or "/bin/bash"
APT_DERIVATIVES = ("ubuntu", "linuxmint", "pop", "kali", "raspbian", "neon")
DNF_DERIVATIVES = ("fedora", "rocky", "almalinux", "rhel", "centos", "alinux", "anolis")
PACMAN_DERIVATIVES = ("arch", "manjaro", "endeavouros", "garuda")


def _extract_function(source: str, name: str) -> str:
    start = source.index(f"{name}() {{")
    return source[start : source.index("\n}", start) + 2]


def _write_executable(path: Path, body: str) -> None:
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(0o755)


@unittest.skipUnless(os.name == "posix" and Path(BASH).exists(), "POSIX bash required")
class HermesDistroFamilySystemPackagesTests(unittest.TestCase):
    def _run_system_packages(
        self, distro: str, *, is_root: bool = False
    ) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        source = SCRIPT.read_text(encoding="utf-8")
        function = _extract_function(source, "install_system_packages")
        hint = _extract_function(source, "show_manual_install_hint")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bindir = root / "bin"
            bindir.mkdir()
            calls = root / "calls.log"
            uid = "0" if is_root else "1000"
            _write_executable(bindir / "id", f'if [ "$1" = "-u" ]; then echo {uid}; else exit 1; fi\n')
            _write_executable(
                bindir / "sudo",
                f'if [ "$1" = "-n" ]; then exit 0; fi\nprintf "sudo|%s\\n" "$*" >> "{calls}"\nexit 0\n',
            )
            for manager in ("apt", "dnf", "pacman"):
                _write_executable(
                    bindir / manager, f'printf "{manager}|%s\\n" "$*" >> "{calls}"\nexit 0\n'
                )
            _write_executable(bindir / "cargo", "exit 1\n")
            script = (
                "set -e\n"
                'log_info() { printf "INFO:%s\\n" "$*"; }\n'
                'log_warn() { printf "WARN:%s\\n" "$*"; }\n'
                'log_success() { printf "SUCCESS:%s\\n" "$*"; }\n'
                f'OS="linux"\nDISTRO="{distro}"\nIS_INTERACTIVE=false\n'
                + hint + "\n" + function + "\n"
                'install_system_packages\nprintf "STATE:%s|%s\\n" "$HAS_RIPGREP" "$HAS_FFMPEG"\n'
            )
            result = subprocess.run(
                [BASH, "-c", script], cwd=root,
                env={"HOME": str(root), "PATH": str(bindir), "LC_ALL": "C"},
                capture_output=True, text=True, timeout=10, check=False,
            )
            log = calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []
            return result, log

    def test_apt_derivatives_install_packages_with_noninteractive_apt(self) -> None:
        for distro in APT_DERIVATIVES:
            with self.subTest(distro=distro):
                result, log = self._run_system_packages(distro)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("STATE:true|true", result.stdout)
                self.assertEqual(
                    log,
                    ["sudo|DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a apt install -y ripgrep ffmpeg"],
                )

    def test_dnf_derivatives_install_packages_with_dnf(self) -> None:
        for distro in DNF_DERIVATIVES:
            with self.subTest(distro=distro):
                result, log = self._run_system_packages(distro)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("STATE:true|true", result.stdout)
                self.assertEqual(
                    log,
                    ["sudo|DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a dnf install -y ripgrep ffmpeg"],
                )

    def test_pacman_derivatives_install_packages_with_pacman(self) -> None:
        for distro in PACMAN_DERIVATIVES:
            with self.subTest(distro=distro):
                result, log = self._run_system_packages(distro)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("STATE:true|true", result.stdout)
                self.assertEqual(
                    log,
                    ["sudo|DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a pacman -S --noconfirm ripgrep ffmpeg"],
                )

    def test_root_install_uses_family_command_without_sudo(self) -> None:
        cases = (
            ("linuxmint", "apt|install -y ripgrep ffmpeg"),
            ("almalinux", "dnf|install -y ripgrep ffmpeg"),
            ("anolis", "dnf|install -y ripgrep ffmpeg"),
            ("endeavouros", "pacman|-S --noconfirm ripgrep ffmpeg"),
        )
        for distro, expected in cases:
            with self.subTest(distro=distro):
                result, log = self._run_system_packages(distro, is_root=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(log, [expected])

    def test_unknown_distro_keeps_generic_manual_guidance(self) -> None:
        result, log = self._run_system_packages("alpine")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(log, [])
        self.assertIn("STATE:false|false", result.stdout)
        self.assertIn("Use your package manager or visit the project homepage", result.stdout)

    def test_manual_hint_uses_family_package_manager(self) -> None:
        hint = _extract_function(SCRIPT.read_text(encoding="utf-8"), "show_manual_install_hint")
        cases = (
            ("ubuntu", "sudo apt install ripgrep"),
            ("linuxmint", "sudo apt install ripgrep"),
            ("kali", "sudo apt install ripgrep"),
            ("fedora", "sudo dnf install ripgrep"),
            ("almalinux", "sudo dnf install ripgrep"),
            ("anolis", "sudo dnf install ripgrep"),
            ("arch", "sudo pacman -S ripgrep"),
            ("manjaro", "sudo pacman -S ripgrep"),
            ("alpine", "Use your package manager or visit the project homepage"),
        )
        for distro, expected in cases:
            with self.subTest(distro=distro):
                script = (
                    'log_info() { printf "%s\\n" "$*"; }\n'
                    f'OS="linux"\nDISTRO="{distro}"\n' + hint + "\nshow_manual_install_hint ripgrep\n"
                )
                result = subprocess.run(
                    [BASH, "-c", script], capture_output=True, text=True, timeout=10, check=False
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(expected, result.stdout)

    def test_print_success_ripgrep_hint_matches_distro_family(self) -> None:
        function = _extract_function(SCRIPT.read_text(encoding="utf-8"), "print_success")
        cases = (
            ("ubuntu", "install ripgrep: sudo apt install ripgrep"),
            ("linuxmint", "install ripgrep: sudo apt install ripgrep"),
            ("fedora", "install ripgrep: sudo dnf install ripgrep"),
            ("almalinux", "install ripgrep: sudo dnf install ripgrep"),
            ("anolis", "install ripgrep: sudo dnf install ripgrep"),
            ("arch", "install ripgrep: sudo pacman -S ripgrep"),
            ("macos", "install ripgrep: brew install ripgrep"),
            ("termux", "install ripgrep: pkg install ripgrep"),
            ("alpine", "install ripgrep: sudo apt install ripgrep (or brew install ripgrep)"),
        )
        for distro, expected in cases:
            with self.subTest(distro=distro):
                script = (
                    'get_command_link_display_dir() { printf "%s\\n" "$PREFIX/bin"; }\n'
                    f'DISTRO="{distro}"\nHAS_NODE=true\nHAS_RIPGREP=false\nSHELL=/bin/bash\n'
                    + function + "\nprint_success\n"
                )
                result = subprocess.run(
                    [BASH, "-c", script], capture_output=True, text=True, timeout=10, check=False
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(expected, result.stdout)


if __name__ == "__main__":
    unittest.main()
