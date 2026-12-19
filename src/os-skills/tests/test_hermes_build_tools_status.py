# SPDX-License-Identifier: Apache-2.0
"""Do not report build tools installed when apt-get update or install fails."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"


class HermesBuildToolsStatusTest(unittest.TestCase):
    def _run_install_python_packages(self, sudo_n_rc: str, apt_rc: str) -> str:
        source = SCRIPT.read_text(encoding="utf-8")
        start = source.index("install_python_packages() {")
        function = source[start : source.index("\n}", start) + 2]
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / "app"
            project.mkdir()
            script = r"""
set -e
log_info() { echo "INFO: $*"; }
log_warn() { echo "WARN: $*"; }
log_success() { echo "SUCCESS: $*"; }
log_error() { echo "ERROR: $*"; }
prompt_yes_no() { return 0; }
dpkg() { return 1; }
command() {
    if [ "$1" = "-v" ] && [ "$2" = "sudo" ]; then return 0; fi
    builtin command "$@"
}
sudo() {
    if [ "$1" = "-n" ]; then return "$SUDO_N_RC"; fi
    return "$APT_RC"
}
uv_stub() { return 0; }
"""
            script += function + "\ninstall_python_packages\n"
            env = {
                "HOME": directory,
                "PATH": os.environ["PATH"],
                "INSTALL_DIR": str(project),
                "INSTALL_MINIMAL": "true",
                "DISTRO": "ubuntu",
                "USE_VENV": "false",
                "PYTHON_PATH": "python3",
                "UV_CMD": "uv_stub",
                "SUDO_N_RC": sudo_n_rc,
                "APT_RC": apt_rc,
            }
            result = subprocess.run(
                ["bash", "-c", script],
                cwd=project,
                env=env,
                text=True,
                capture_output=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout

    def test_failed_apt_does_not_report_success_passwordless_sudo(self) -> None:
        output = self._run_install_python_packages(sudo_n_rc="0", apt_rc="1")
        self.assertNotIn("SUCCESS: Build tools installed", output)
        self.assertIn("WARN: Failed to install build tools", output)

    def test_failed_apt_does_not_report_success_interactive_sudo(self) -> None:
        output = self._run_install_python_packages(sudo_n_rc="1", apt_rc="1")
        self.assertNotIn("SUCCESS: Build tools installed", output)
        self.assertIn("WARN: Failed to install build tools", output)

    def test_successful_apt_reports_success(self) -> None:
        for sudo_n_rc in ("0", "1"):
            with self.subTest(sudo_n_rc=sudo_n_rc):
                output = self._run_install_python_packages(
                    sudo_n_rc=sudo_n_rc, apt_rc="0"
                )
                self.assertIn("SUCCESS: Build tools installed", output)
                self.assertNotIn("WARN: Failed to install build tools", output)


if __name__ == "__main__":
    unittest.main()
