#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Build tools must be installed when the installer runs as root without sudo.

The Debian/Ubuntu branch of install_python_packages() only handled `sudo`,
so a root container (no sudo installed) silently skipped build-essential,
python3-dev and libffi-dev.
"""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"


class HermesBuildToolsRootTests(unittest.TestCase):
    def _run(self, *, root: bool, sudo_present: bool, apt_rc: str = "0") -> tuple[subprocess.CompletedProcess, str]:
        source = SCRIPT.read_text(encoding="utf-8")
        start = source.index("install_python_packages() {")
        function = source[start : source.index("\n}", start) + 2]
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / "app"
            project.mkdir()
            record = Path(directory) / "calls.log"
            script = '''
set -e
log_info() { echo "INFO: $*"; }
log_warn() { echo "WARN: $*"; }
log_success() { echo "SUCCESS: $*"; }
log_error() { echo "ERROR: $*"; }
prompt_yes_no() { return 0; }
dpkg() { return 1; }
id() { if [ "$1" = "-u" ]; then echo "$ROOT_UID"; else builtin command id "$@"; fi; }
command() {
    if [ "$1" = "-v" ] && [ "$2" = "sudo" ]; then return "$SUDO_PRESENT"; fi
    builtin command "$@"
}
sudo() { echo "SUDO: $*" >> "$CALLS"; return "$APT_RC"; }
apt-get() { echo "APT-GET: $*" >> "$CALLS"; return "$APT_RC"; }
uv_stub() { return 0; }
''' + function + "\ninstall_python_packages\n"
            env = {
                "HOME": directory,
                "PATH": os.environ["PATH"],
                "INSTALL_DIR": str(project),
                "INSTALL_MINIMAL": "true",
                "DISTRO": "ubuntu",
                "USE_VENV": "false",
                "PYTHON_PATH": "python3",
                "UV_CMD": "uv_stub",
                "ROOT_UID": "0" if root else "1000",
                "SUDO_PRESENT": "0" if sudo_present else "1",
                "APT_RC": apt_rc,
                "CALLS": str(record),
            }
            result = subprocess.run(
                ["bash", "-c", script],
                cwd=str(project),
                env=env,
                text=True,
                capture_output=True,
                timeout=15,
                check=False,
            )
            calls = record.read_text(encoding="utf-8") if record.is_file() else ""
        return result, calls

    def test_root_installs_build_tools_without_sudo(self):
        for sudo_present, expected_calls in ((False, "APT-GET:"), (True, "APT-GET:")):
            with self.subTest(sudo_present=sudo_present):
                result, calls = self._run(root=True, sudo_present=sudo_present)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("SUCCESS: Build tools installed", result.stdout)
                self.assertIn("build-essential python3-dev libffi-dev", calls)
                self.assertIn(expected_calls, calls)
                self.assertNotIn("SUDO:", calls)

    def test_non_root_without_sudo_warns_and_does_not_touch_apt(self):
        result, calls = self._run(root=False, sudo_present=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("neither root nor sudo is available", result.stdout)
        self.assertNotIn("SUCCESS: Build tools installed", result.stdout)
        self.assertEqual(calls, "")

    def test_root_failure_is_reported_without_claiming_success(self):
        result, calls = self._run(root=True, sudo_present=False, apt_rc="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("WARN: Failed to install build tools", result.stdout)
        self.assertNotIn("SUCCESS: Build tools installed", result.stdout)
        self.assertIn("APT-GET:", calls)

if __name__ == "__main__":
    unittest.main()
