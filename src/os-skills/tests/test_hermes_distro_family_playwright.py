# SPDX-License-Identifier: Apache-2.0
"""Verify install-hermes Playwright setup recognizes Linux derivative distros."""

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
class HermesDistroFamilyPlaywrightTests(unittest.TestCase):
    def _run_node_deps(
        self, distro: str, *, npx_exit: int = 0
    ) -> tuple[subprocess.CompletedProcess[str], list[str], list[str]]:
        function = _extract_function(SCRIPT.read_text(encoding="utf-8"), "install_node_deps")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bindir = root / "bin"
            bindir.mkdir()
            project = root / "hermes app"
            project.mkdir()
            (project / "package.json").write_text("{}\n", encoding="utf-8")
            (project / "ui-tui").mkdir()
            (project / "ui-tui" / "package.json").write_text("{}\n", encoding="utf-8")
            npx_log = root / "npx.log"
            sudo_log = root / "sudo.log"
            _write_executable(bindir / "npm", "exit 0\n")
            _write_executable(bindir / "pacman", "exit 0\n")
            _write_executable(
                bindir / "npx",
                f'printf "%s|%s\\n" "$(pwd -P)" "$*" >> "{npx_log}"\nexit {npx_exit}\n',
            )
            _write_executable(
                bindir / "sudo",
                f'if [ "$1" = "-n" ]; then exit 0; fi\nprintf "%s\\n" "$*" >> "{sudo_log}"\nexit 0\n',
            )
            _write_executable(bindir / "id", 'if [ "$1" = "-u" ]; then echo 1000; else exit 1; fi\n')
            harness = (
                "set -e\n"
                'log_info() { printf "INFO:%s\\n" "$*"; }\n'
                'log_warn() { printf "WARN:%s\\n" "$*"; }\n'
                'log_success() { printf "SUCCESS:%s\\n" "$*"; }\n' + function + "\ninstall_node_deps\n"
            )
            env = {
                "HOME": str(root), "PATH": str(bindir), "INSTALL_DIR": str(project),
                "INSTALL_MINIMAL": "false", "DISTRO": distro, "HAS_NODE": "true",
                "NPM_REGISTRY": "https://mirror.example.invalid/", "LC_ALL": "C",
            }
            result = subprocess.run(
                [BASH, "-c", harness], cwd=root, env=env,
                capture_output=True, text=True, timeout=10, check=False,
            )
            npx_calls = npx_log.read_text(encoding="utf-8").splitlines() if npx_log.exists() else []
            sudo_calls = sudo_log.read_text(encoding="utf-8").splitlines() if sudo_log.exists() else []
            return result, npx_calls, sudo_calls

    def test_apt_derivatives_use_playwright_with_deps(self) -> None:
        for distro in ("ubuntu", "linuxmint", "pop", "kali", "neon", "devuan"):
            with self.subTest(distro=distro):
                result, npx_calls, _ = self._run_node_deps(distro)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("Playwright may request sudo", result.stdout)
                self.assertEqual(len(npx_calls), 1, npx_calls)
                self.assertTrue(
                    npx_calls[0].endswith("|--yes playwright install --with-deps chromium"), npx_calls
                )
                self.assertIn("SUCCESS:Browser engine setup complete", result.stdout)

    def test_rpm_derivatives_print_dnf_guidance_including_almalinux(self) -> None:
        for distro in ("fedora", "rhel", "centos", "rocky", "almalinux", "alinux", "anolis"):
            with self.subTest(distro=distro):
                result, npx_calls, _ = self._run_node_deps(distro)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("RPM-based systems", result.stdout)
                self.assertIn(
                    "sudo dnf install nss atk at-spi2-core cups-libs libdrm libxkbcommon "
                    "mesa-libgbm pango cairo alsa-lib",
                    result.stdout,
                )
                self.assertNotIn(
                    f"does not support automatic dependency installation on {distro}", result.stdout
                )
                self.assertEqual(len(npx_calls), 1, npx_calls)
                self.assertTrue(npx_calls[0].endswith("|--yes playwright install chromium"), npx_calls)

    def test_pacman_derivatives_install_chromium_system_libs(self) -> None:
        for distro in ("arch", "manjaro", "endeavouros", "garuda"):
            with self.subTest(distro=distro):
                result, npx_calls, sudo_calls = self._run_node_deps(distro)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("installing Chromium system dependencies via pacman", result.stdout)
                self.assertEqual(len(sudo_calls), 1, sudo_calls)
                self.assertIn("NEEDRESTART_MODE=a pacman -S --noconfirm --needed", sudo_calls[0])
                self.assertIn("nss atk at-spi2-core cups libdrm libxkbcommon", sudo_calls[0])
                self.assertEqual(len(npx_calls), 1, npx_calls)
                self.assertTrue(npx_calls[0].endswith("|--yes playwright install chromium"), npx_calls)

    def test_unknown_distro_keeps_generic_playwright_fallback(self) -> None:
        result, npx_calls, sudo_calls = self._run_node_deps("alpine")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(
            "Playwright does not support automatic dependency installation on alpine.", result.stdout
        )
        self.assertEqual(sudo_calls, [])
        self.assertEqual(len(npx_calls), 1, npx_calls)
        self.assertTrue(npx_calls[0].endswith("|--yes playwright install chromium"), npx_calls)

    def test_derivative_failures_warn_without_reporting_success(self) -> None:
        for distro in ("linuxmint", "almalinux", "anolis", "manjaro"):
            with self.subTest(distro=distro):
                result, npx_calls, _ = self._run_node_deps(distro, npx_exit=1)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("WARN:Playwright browser installation failed", result.stdout)
                self.assertNotIn("SUCCESS:Browser engine setup complete", result.stdout)
                self.assertEqual(len(npx_calls), 1, npx_calls)


if __name__ == "__main__":
    unittest.main()
