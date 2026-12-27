# SPDX-License-Identifier: Apache-2.0
"""Do not report build tools installed when apt-get update or install fails."""

import os
import shutil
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
id() { if [ "$1" = "-u" ]; then echo 1000; else builtin command id "$@"; fi; }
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
                "IS_INTERACTIVE": "true",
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

    def _run_install_uv_stage(self, curl_body: str, tail: str = "") -> subprocess.CompletedProcess[str]:
        source = SCRIPT.read_text(encoding="utf-8")
        uv_start = source.index("install_uv() {")
        uv_function = source[uv_start : source.index("\n}", uv_start) + 2]
        with tempfile.TemporaryDirectory() as directory:
            root, home, bindir = Path(directory), Path(directory) / "home", Path(directory) / "bin"
            home.mkdir()
            bindir.mkdir()
            for tool in ("sh", "mkdir", "chmod", "cat"):
                if resolved := shutil.which(tool):
                    (bindir / tool).symlink_to(resolved)
            curl_stub = bindir / "curl"
            curl_stub.write_text("#!/bin/sh\n" + curl_body, encoding="utf-8")
            curl_stub.chmod(0o755)
            script = (
                'set -e\nDISTRO=ubuntu\nlog_info() { echo "INFO: $*"; }\nlog_warn() { echo "WARN: $*"; }\n'
                f'log_success() {{ echo "SUCCESS: $*"; }}\nlog_error() {{ echo "ERROR: $*"; }}\n{uv_function}\ninstall_uv\n{tail}'
            )
            return subprocess.run(["/bin/bash", "-c", script], cwd=root, env={"HOME": str(home), "PATH": str(bindir), "LC_ALL": "C"}, text=True, capture_output=True, timeout=10, check=False)

    def test_uv_pipefail_stays_scoped_and_does_not_leak_to_later_stages(self) -> None:
        curl_body = 'cat <<"EOF"\nmkdir -p "$HOME/.local/bin"\nprintf \'#!/bin/sh\\necho "uv 0.9.1"\\n\' > "$HOME/.local/bin/uv"\nchmod +x "$HOME/.local/bin/uv"\nEOF\n'
        tail = 'if shopt -qo pipefail; then echo "PIPEFAIL_LEAKED=true"; else echo "PIPEFAIL_LEAKED=false"; fi\nfalse | true\necho "OUTER_PIPELINE_SURVIVED=true"\n'
        result = self._run_install_uv_stage(curl_body, tail=tail)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("SUCCESS: uv installed (uv 0.9.1)", result.stdout)
        self.assertIn("PIPEFAIL_LEAKED=false", result.stdout)
        self.assertIn("OUTER_PIPELINE_SURVIVED=true", result.stdout)

    def test_failed_uv_download_never_reports_uv_installed_status(self) -> None:
        result = self._run_install_uv_stage("exit 7\n")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("ERROR: Failed to install uv", result.stdout)
        self.assertNotIn("uv installed", result.stdout)

    def test_unusable_downloaded_uv_never_reports_uv_installed_status(self) -> None:
        curl_body = 'cat <<"EOF"\nmkdir -p "$HOME/.local/bin"\nprintf \'#!/bin/sh\\nprintf "   \\r\\n"\\n\' > "$HOME/.local/bin/uv"\nchmod +x "$HOME/.local/bin/uv"\nEOF\n'
        result = self._run_install_uv_stage(curl_body)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("ERROR: uv was installed but no usable uv binary could be executed", result.stdout)
        self.assertIn("https://docs.astral.sh/uv/getting-started/installation/", result.stdout)
        self.assertNotIn("SUCCESS: uv installed", result.stdout)

    def test_check_git_function_rejects_failing_git_probe_and_accepts_valid_version(self) -> None:
        source = SCRIPT.read_text(encoding="utf-8")
        start = source.index("check_git() {")
        function = source[start : source.index("\n}", start) + 2]
        for git_body, expected_rc, expected_token in (
            ("echo 'broken git shim' >&2; return 1", 1, "sudo apt update && sudo apt install git"),
            ("echo 'git version 2.43.0'; return 0", 0, "SUCCESS: Git 2.43.0 found"),
        ):
            with self.subTest(expected_rc=expected_rc):
                script = (
                    'set -e\nlog_info() { echo "INFO: $*"; }\nlog_success() { echo "SUCCESS: $*"; }\n'
                    'log_error() { echo "ERROR: $*"; }\nOS="linux"\nDISTRO="ubuntu"\n'
                    f"git() {{ {git_body}; }}\n{function}\ncheck_git\n"
                )
                result = subprocess.run(
                    ["bash", "-c", script], text=True, capture_output=True, timeout=10, check=False,
                )
                self.assertEqual(result.returncode, expected_rc, result.stdout + result.stderr)
                self.assertIn(expected_token, result.stdout)
                if expected_rc != 0:
                    self.assertIn("ERROR: Git on PATH is not usable", result.stdout)
                    self.assertNotIn("SUCCESS: Git", result.stdout)

    def test_install_system_packages_function_rejects_broken_and_accepts_healthy_probes(self) -> None:
        source = SCRIPT.read_text(encoding="utf-8")
        start = source.index("install_system_packages() {")
        function = source[start : source.index("\n}", start) + 2]
        cases = (
            ("echo 'rg dead' >&2; return 127", "printf '  \\r\\n'; return 0", "false", "false", "WARN: ripgrep on PATH is not usable"),
            ("echo 'ripgrep 14.1.0'; return 0", "echo 'ffmpeg version 6.1.1 Copyright'; return 0", "true", "true", "SUCCESS: ffmpeg 6.1.1 found"),
        )
        for rg_body, ff_body, exp_rg, exp_ff, expected_token in cases:
            with self.subTest(exp_rg=exp_rg, exp_ff=exp_ff), tempfile.TemporaryDirectory() as directory:
                home, bindir = Path(directory) / "home", Path(directory) / "bin"
                home.mkdir()
                bindir.mkdir()
                script = (
                    'set -e\nOS="linux"\nDISTRO="alpine"\nIS_INTERACTIVE=false\nid() { echo 1000; }\nlog_info() { echo "INFO: $*"; }\n'
                    'log_warn() { echo "WARN: $*"; }\nlog_success() { echo "SUCCESS: $*"; }\nshow_manual_install_hint() { echo "HINT: $1"; }\n'
                    'cargo() { return 1; }\n'
                    f'rg() {{ {rg_body}; }}\nffmpeg() {{ {ff_body}; }}\n{function}\ninstall_system_packages\nprintf "STATE:%s|%s\\n" "$HAS_RIPGREP" "$HAS_FFMPEG"\n'
                )
                result = subprocess.run(
                    ["/bin/bash", "-c", script],
                    env={"HOME": str(home), "PATH": str(bindir), "LC_ALL": "C"},
                    text=True,
                    capture_output=True,
                    timeout=10,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(expected_token, result.stdout)
                self.assertIn(f"STATE:{exp_rg}|{exp_ff}", result.stdout)
                self.assertNotIn("rg dead", result.stderr)
                if exp_rg == "false":
                    self.assertIn("WARN: ffmpeg on PATH is not usable", result.stdout)
                    self.assertIn("HINT: ripgrep", result.stdout)
                    self.assertIn("HINT: ffmpeg", result.stdout)


if __name__ == "__main__":
    unittest.main()
