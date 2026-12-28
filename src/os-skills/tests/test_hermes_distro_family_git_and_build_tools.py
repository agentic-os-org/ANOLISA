# SPDX-License-Identifier: Apache-2.0
"""Verify install-hermes git guidance and build-tool checks cover Linux derivatives."""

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


def _extract_function(source: str, name: str) -> str:
    start = source.index(f"{name}() {{")
    return source[start : source.index("\n}", start) + 2]


def _write_executable(path: Path, body: str) -> None:
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(0o755)


@unittest.skipUnless(os.name == "posix" and Path(BASH).exists(), "POSIX bash required")
class HermesDistroFamilyGitAndBuildToolsTests(unittest.TestCase):
    def _run_check_git(self, distro: str, git_body: str) -> subprocess.CompletedProcess[str]:
        function = _extract_function(SCRIPT.read_text(encoding="utf-8"), "check_git")
        script = (
            "set -e\n"
            'log_info() { printf "INFO:%s\\n" "$*"; }\n'
            'log_success() { printf "SUCCESS:%s\\n" "$*"; }\n'
            'log_error() { printf "ERROR:%s\\n" "$*"; }\n'
            f'OS="linux"\nDISTRO="{distro}"\nGIT_VERSION=""\n'
            f"git() {{ {git_body}; }}\n" + function + "\ncheck_git\n"
        )
        return subprocess.run(
            [BASH, "-c", script], capture_output=True, text=True, timeout=10, check=False
        )

    def test_check_git_guidance_uses_family_package_manager(self) -> None:
        cases = (
            ("ubuntu", "sudo apt update && sudo apt install git"),
            ("linuxmint", "sudo apt update && sudo apt install git"),
            ("pop", "sudo apt update && sudo apt install git"),
            ("kali", "sudo apt update && sudo apt install git"),
            ("fedora", "sudo dnf install git"),
            ("rocky", "sudo dnf install git"),
            ("almalinux", "sudo dnf install git"),
            ("anolis", "sudo dnf install git"),
            ("arch", "sudo pacman -S git"),
            ("manjaro", "sudo pacman -S git"),
            ("endeavouros", "sudo pacman -S git"),
        )
        for distro, expected in cases:
            with self.subTest(distro=distro):
                result = self._run_check_git(distro, "echo 'broken git shim' >&2; return 1")
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(expected, result.stdout)
                self.assertNotIn("Use your package manager to install git", result.stdout)

    def test_check_git_unknown_distro_keeps_generic_guidance(self) -> None:
        result = self._run_check_git("alpine", "echo 'broken git shim' >&2; return 1")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("Use your package manager to install git", result.stdout)

    def test_check_git_accepts_valid_git_on_derivative_distros(self) -> None:
        for distro in ("linuxmint", "almalinux", "anolis", "manjaro"):
            with self.subTest(distro=distro):
                result = self._run_check_git(distro, "echo 'git version 2.43.0'; return 0")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("SUCCESS:Git 2.43.0 found", result.stdout)

    def _run_build_tools_check(self, distro: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        function = _extract_function(SCRIPT.read_text(encoding="utf-8"), "install_python_packages")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / "app"
            project.mkdir()
            bindir = root / "bin"
            bindir.mkdir()
            calls = root / "calls.log"
            _write_executable(
                bindir / "sudo",
                f'if [ "$1" = "-n" ]; then exit 0; fi\nprintf "sudo|%s\\n" "$*" >> "{calls}"\nexit 0\n',
            )
            _write_executable(bindir / "dpkg", "exit 1\n")
            script = (
                "set -e\n"
                'log_info() { printf "INFO:%s\\n" "$*"; }\n'
                'log_warn() { printf "WARN:%s\\n" "$*"; }\n'
                'log_success() { printf "SUCCESS:%s\\n" "$*"; }\n'
                'log_error() { printf "ERROR:%s\\n" "$*"; }\n'
                'prompt_yes_no() { return 0; }\n'
                "uv_stub() { return 0; }\n" + function + "\ninstall_python_packages\n"
            )
            env = {
                "HOME": str(root), "PATH": str(bindir), "INSTALL_DIR": str(project),
                "INSTALL_MINIMAL": "true", "DISTRO": distro, "USE_VENV": "false",
                "PYTHON_PATH": "python3", "UV_CMD": "uv_stub", "LC_ALL": "C",
            }
            result = subprocess.run(
                [BASH, "-c", script], cwd=project, env=env,
                capture_output=True, text=True, timeout=10, check=False,
            )
            log = calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []
            return result, log

    def test_build_tools_check_runs_for_apt_derivatives(self) -> None:
        for distro in ("linuxmint", "pop", "kali", "raspbian"):
            with self.subTest(distro=distro):
                result, log = self._run_build_tools_check(distro)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertTrue(any("apt-get update -qq" in line for line in log), log)
                self.assertTrue(
                    any(
                        "apt-get install -y -qq build-essential python3-dev libffi-dev" in line
                        for line in log
                    ),
                    log,
                )

    def test_build_tools_check_stays_off_for_non_apt_families(self) -> None:
        for distro in ("fedora", "rocky", "almalinux", "anolis", "arch", "manjaro", "alpine"):
            with self.subTest(distro=distro):
                result, log = self._run_build_tools_check(distro)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(log, [], f"unexpected apt-get call for {distro}: {log}")


if __name__ == "__main__":
    unittest.main()
