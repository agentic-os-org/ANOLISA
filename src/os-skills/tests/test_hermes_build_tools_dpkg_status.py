# SPDX-License-Identifier: Apache-2.0
"""Require dpkg -s Status to be ok installed for Hermes Debian build tools."""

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
BUILD_PACKAGES = ("gcc", "python3-dev", "libffi-dev")


def _extract_install_python_packages() -> str:
    source = SCRIPT.read_text(encoding="utf-8")
    start = source.index("install_python_packages() {")
    return source[start : source.index("\n}", start) + 2]


@unittest.skipUnless(os.name == "posix" and Path(BASH).exists(), "POSIX bash required")
class HermesBuildToolsDpkgStatusTest(unittest.TestCase):
    def _run_with_dpkg_body(
        self, dpkg_body: str
    ) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        function = _extract_install_python_packages()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / "app"
            project.mkdir()
            calls = root / "calls.log"
            script = (
                "set -e\n"
                'log_info() { printf "INFO:%s\\n" "$*"; }\n'
                'log_warn() { printf "WARN:%s\\n" "$*"; }\n'
                'log_success() { printf "SUCCESS:%s\\n" "$*"; }\n'
                'log_error() { printf "ERROR:%s\\n" "$*"; }\n'
                "prompt_yes_no() { return 0; }\n"
                "id() { if [ \"$1\" = \"-u\" ]; then echo 1000; else builtin command id \"$@\"; fi; }\n"
                "command() {\n"
                "    if [ \"$1\" = \"-v\" ] && [ \"$2\" = \"sudo\" ]; then return 0; fi\n"
                "    builtin command \"$@\"\n"
                "}\n"
                f"sudo() {{ if [ \"$1\" = \"-n\" ]; then return 0; fi; printf '%s\\n' \"$*\" >> '{calls}'; return 0; }}\n"
                f"dpkg() {{\n{dpkg_body}\n}}\n"
                "uv_stub() { return 0; }\n"
                + function
                + "\ninstall_python_packages\n"
            )
            env = {
                "HOME": str(root),
                "PATH": os.environ["PATH"],
                "INSTALL_DIR": str(project),
                "INSTALL_MINIMAL": "true",
                "DISTRO": "debian",
                "USE_VENV": "false",
                "PYTHON_PATH": "python3",
                "UV_CMD": "uv_stub",
                "LC_ALL": "C",
            }
            result = subprocess.run(
                [BASH, "-c", script],
                cwd=project,
                env=env,
                text=True,
                capture_output=True,
                timeout=10,
                check=False,
            )
            log = calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []
            return result, log

    def test_non_installed_dpkg_states_trigger_build_tools_install(self) -> None:
        cases = (
            ("config-files", "printf 'Package: %s\\nStatus: deinstall ok config-files\\n' \"$2\"; return 0;"),
            ("half-installed", "printf 'Package: %s\\nStatus: install ok half-installed\\n' \"$2\"; return 0;"),
            ("half-configured", "printf 'Package: %s\\nStatus: install ok half-configured\\n' \"$2\"; return 0;"),
            ("reinstreq", "printf 'Package: %s\\nStatus: install reinstreq installed\\n' \"$2\"; return 0;"),
            ("nonzero-exit", "printf 'Package: %s\\nStatus: install ok installed\\n' \"$2\"; return 1;"),
        )
        for label, body in cases:
            with self.subTest(state=label):
                result, log = self._run_with_dpkg_body(body)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertTrue(
                    any("apt-get install -y -qq build-essential python3-dev libffi-dev" in line for line in log),
                    f"expected apt-get install for {label}, got calls={log!r}, out={result.stdout!r}",
                )

    def test_installed_and_held_dpkg_states_skip_apt(self) -> None:
        cases = (
            ("all-installed", "printf 'Package: %s\\nStatus: install ok installed\\n' \"$2\"; return 0;"),
            (
                "one-held",
                'if [ "$2" = "gcc" ]; then printf "Package: gcc\\nStatus: hold ok installed\\n"; '
                'else printf "Package: %s\\nStatus: install ok installed\\n" "$2"; fi; return 0;',
            ),
        )
        for label, body in cases:
            with self.subTest(state=label):
                result, log = self._run_with_dpkg_body(body)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(log, [], f"unexpected apt-get calls for {label}: {log!r}")
                self.assertNotIn("SUCCESS: Build tools installed", result.stdout)

    @unittest.skipUnless(shutil.which("dpkg"), "requires real dpkg")
    def test_real_dpkg_status_file_states(self) -> None:
        for state, expect_install in (
            ("install ok installed", False),
            ("hold ok installed", False),
            ("deinstall ok config-files", True),
            ("install ok half-installed", True),
        ):
            with self.subTest(state=state), tempfile.TemporaryDirectory() as td:
                admindir = Path(td)
                (admindir / "updates").mkdir()
                stanzas = []
                for pkg in BUILD_PACKAGES:
                    pkg_state = state if pkg == "libffi-dev" else "install ok installed"
                    stanzas.append(
                        f"Package: {pkg}\nStatus: {pkg_state}\nArchitecture: amd64\n"
                        "Version: 1.0\nMaintainer: Test <test@example.org>\n"
                        "Description: test fixture\n"
                    )
                (admindir / "status").write_text("\n".join(stanzas) + "\n", encoding="utf-8")
                body = f'command dpkg --admindir="{admindir}" "$@"'
                result, log = self._run_with_dpkg_body(body)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                if expect_install:
                    self.assertTrue(
                        any("apt-get install -y -qq build-essential python3-dev libffi-dev" in line for line in log),
                        f"expected apt-get install for {state}, got {log!r}",
                    )
                else:
                    self.assertEqual(log, [], f"unexpected apt-get calls for {state}: {log!r}")


if __name__ == "__main__":
    unittest.main()
