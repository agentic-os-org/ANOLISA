# SPDX-License-Identifier: Apache-2.0
"""Verify install_uv() propagates curl failures across the curl | sh pipeline."""

import sys

sys.dont_write_bytecode = True

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"
EXPECTED_CURL_ARGS = "--proto =https --proto-redir =https -LsSf https://astral.sh/uv/install.sh"
MANUAL_INSTALL_URL = "https://docs.astral.sh/uv/getting-started/installation/"


def _populate_minimal_bin(bindir: Path, tools: tuple[str, ...] = ("sh", "mkdir", "chmod", "cat")) -> None:
    bindir.mkdir(parents=True, exist_ok=True)
    for tool in tools:
        if (resolved := shutil.which(tool)) and not (bindir / tool).exists():
            (bindir / tool).symlink_to(resolved)


def _write_executable(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


@unittest.skipUnless(os.name == "posix" and Path("/bin/bash").is_file(), "POSIX bash required")
class HermesInstallUvPipefailTest(unittest.TestCase):
    def _run_install_uv(
        self, *, curl_body: str, distro: str = "ubuntu", home_name: str = "home", preinstall_dir: str | None = None
    ) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        source = SCRIPT.read_text(encoding="utf-8")
        start = source.index("install_uv() {")
        function = source[start : source.index("\n}", start) + 2]
        with tempfile.TemporaryDirectory() as directory:
            root, home, bindir = Path(directory), Path(directory) / home_name, Path(directory) / "bin"
            calls_log = root / "curl_calls.log"
            home.mkdir(parents=True, exist_ok=True)
            calls_log.write_text("", encoding="utf-8")
            _populate_minimal_bin(bindir)
            if preinstall_dir is not None:
                _write_executable(home / preinstall_dir / "uv", '#!/bin/sh\necho "uv 0.8.0"\n')
            _write_executable(bindir / "curl", '#!/bin/sh\nprintf "%s\\n" "$*" >> "$CURL_CALLS_LOG"\n' + curl_body)
            script = (
                'set -e\nlog_info() { echo "INFO: $*"; }\nlog_warn() { echo "WARN: $*"; }\n'
                f'log_success() {{ echo "SUCCESS: $*"; }}\nlog_error() {{ echo "ERROR: $*"; }}\n{function}\ninstall_uv\n'
                'printf "UV_CMD=%s\\n" "${UV_CMD:-}"\nif shopt -qo pipefail; then echo "PIPEFAIL=on"; else echo "PIPEFAIL=off"; fi\n'
            )
            env = {"HOME": str(home), "PATH": str(bindir), "DISTRO": distro, "CURL_CALLS_LOG": str(calls_log), "LC_ALL": "C"}
            result = subprocess.run(["/bin/bash", "-c", script], cwd=root, env=env, capture_output=True, text=True, timeout=10, check=False)
            return result, calls_log.read_text(encoding="utf-8").splitlines()

    def test_curl_empty_stdout_failures_trigger_failed_to_install_uv(self) -> None:
        cases = (
            (6, "curl: (6) Could not resolve host: astral.sh"),
            (7, "curl: (7) Failed to connect to astral.sh port 443"),
            (22, "curl: (22) The requested URL returned error: 503"),
            (60, "curl: (60) SSL certificate problem: unable to get local issuer certificate"),
        )
        for exit_code, diagnostic in cases:
            with self.subTest(curl_exit_code=exit_code):
                result, calls = self._run_install_uv(curl_body=f'printf "%s\\n" "{diagnostic}" >&2\nexit {exit_code}\n')
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(calls, [EXPECTED_CURL_ARGS])
                self.assertIn("ERROR: Failed to install uv", result.stdout)
                self.assertIn(MANUAL_INSTALL_URL, result.stdout)
                self.assertNotIn("uv installed but not found on PATH", result.stdout)
                self.assertNotIn("Try adding ~/.local/bin to your PATH", result.stdout)
                self.assertIn(diagnostic, result.stderr)

    def test_curl_midstream_failure_after_partial_comment_still_fails(self) -> None:
        curl_body = 'printf "# partial uv installer payload\\n"\nprintf "curl: (18) transfer closed with outstanding read data remaining\\n" >&2\nexit 18\n'
        result, calls = self._run_install_uv(curl_body=curl_body)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(calls, [EXPECTED_CURL_ARGS])
        self.assertIn("ERROR: Failed to install uv", result.stdout)
        self.assertIn(MANUAL_INSTALL_URL, result.stdout)
        self.assertNotIn("uv installed but not found on PATH", result.stdout)
        self.assertIn("curl: (18)", result.stderr)

    def test_shell_installer_failure_after_successful_curl_reports_failure(self) -> None:
        result, calls = self._run_install_uv(curl_body='printf \'echo "installer script stderr" >&2; exit 42\\n\'\nexit 0\n')
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(calls, [EXPECTED_CURL_ARGS])
        self.assertIn("ERROR: Failed to install uv", result.stdout)
        self.assertIn(MANUAL_INSTALL_URL, result.stdout)
        self.assertNotIn("uv installed but not found on PATH", result.stdout)
        self.assertNotIn("installer script stderr", result.stderr)

    def test_successful_pipeline_without_uv_binary_keeps_path_diagnostic(self) -> None:
        result, calls = self._run_install_uv(curl_body='printf "exit 0\\n"\nexit 0\n')
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(calls, [EXPECTED_CURL_ARGS])
        self.assertIn("ERROR: uv installed but not found on PATH", result.stdout)
        self.assertIn("Try adding ~/.local/bin to your PATH and re-running", result.stdout)
        self.assertNotIn("Failed to install uv", result.stdout)

    def test_successful_pipeline_installs_uv_into_local_and_cargo_dirs(self) -> None:
        for rel_dir, home_name in ((".local/bin", "home"), (".cargo/bin", "spaced home")):
            with self.subTest(rel_dir=rel_dir, home_name=home_name):
                curl_body = f'cat <<"EOF"\nmkdir -p "$HOME/{rel_dir}"\nprintf \'#!/bin/sh\\necho "uv 0.9.1"\\n\' > "$HOME/{rel_dir}/uv"\nchmod +x "$HOME/{rel_dir}/uv"\nEOF\n'
                result, calls = self._run_install_uv(curl_body=curl_body, home_name=home_name)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(calls, [EXPECTED_CURL_ARGS])
                self.assertIn("SUCCESS: uv installed (uv 0.9.1)", result.stdout)
                self.assertIn(f"{rel_dir}/uv", result.stdout)
                self.assertIn("PIPEFAIL=off", result.stdout)

    def test_termux_and_preinstalled_uv_skip_download_pipeline(self) -> None:
        cases = (("termux", "termux", None), ("existing_local", "ubuntu", ".local/bin"), ("existing_cargo", "ubuntu", ".cargo/bin"))
        for label, distro, preinstall_dir in cases:
            with self.subTest(case=label):
                result, calls = self._run_install_uv(curl_body='echo "unexpected curl invocation" >&2\nexit 99\n', distro=distro, preinstall_dir=preinstall_dir)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(calls, [])
                self.assertNotIn("Failed to install uv", result.stdout)

    def test_full_script_entrypoint_exits_on_curl_failure_before_check_python(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root, home, bindir = Path(directory), Path(directory) / "home", Path(directory) / "bin"
            home.mkdir()
            _populate_minimal_bin(bindir, tools=("sh",))
            _write_executable(bindir / "uname", "#!/bin/sh\necho Darwin\n")
            _write_executable(bindir / "curl", '#!/bin/sh\necho "curl: (22) The requested URL returned error: 404" >&2\nexit 22\n')
            bash_env = root / "bash-env"
            bash_env.write_text('set -T\ntrap \'if [[ "$BASH_COMMAND" == check_python ]]; then echo CHECK_PYTHON_REACHED; exit 0; fi\' DEBUG\n', encoding="utf-8")
            env = {"BASH_ENV": str(bash_env), "HOME": str(home), "PATH": str(bindir), "LC_ALL": "C"}
            result = subprocess.run(["/bin/bash", str(SCRIPT), "--skip-tokenless"], cwd=root, env=env, capture_output=True, text=True, timeout=10, check=False)
            combined = result.stdout + result.stderr
            self.assertEqual(result.returncode, 1, combined)
            self.assertIn("Failed to install uv", combined)
            self.assertIn(MANUAL_INSTALL_URL, combined)
            self.assertNotIn("uv installed but not found on PATH", combined)
            self.assertNotIn("CHECK_PYTHON_REACHED", combined)


    def test_unusable_downloaded_uv_binary_reports_manual_install_guidance(self) -> None:
        curl_body = 'cat <<"EOF"\nmkdir -p "$HOME/.local/bin"\nprintf \'#!/bin/sh\\necho "bad arch" >&2\\nexit 126\\n\' > "$HOME/.local/bin/uv"\nchmod +x "$HOME/.local/bin/uv"\nEOF\n'
        result, calls = self._run_install_uv(curl_body=curl_body)
        self.assertEqual((result.returncode, calls), (1, [EXPECTED_CURL_ARGS]), result.stdout + result.stderr)
        self.assertIn("ERROR: uv was installed but no usable uv binary could be executed", result.stdout)
        self.assertIn(MANUAL_INSTALL_URL, result.stdout)
        self.assertNotIn("SUCCESS: uv installed", result.stdout)

    def test_broken_preinstalled_uv_falls_through_to_curl_pipeline_with_pipefail(self) -> None:
        source = SCRIPT.read_text(encoding="utf-8")
        function = source[source.index("install_uv() {") : source.index("\n}", source.index("install_uv() {")) + 2]
        with tempfile.TemporaryDirectory() as directory:
            root, home, bindir = Path(directory), Path(directory) / "home", Path(directory) / "bin"
            home.mkdir()
            _populate_minimal_bin(bindir)
            _write_executable(bindir / "uv", "#!/bin/sh\nexit 127\n")
            _write_executable(bindir / "curl", '#!/bin/sh\necho "curl: (22) HTTP 503" >&2\nexit 22\n')
            script = f'set -e\nlog_info() {{ echo "INFO: $*"; }}\nlog_warn() {{ echo "WARN: $*"; }}\nlog_success() {{ echo "SUCCESS: $*"; }}\nlog_error() {{ echo "ERROR: $*"; }}\n{function}\ninstall_uv\n'
            result = subprocess.run(["/bin/bash", "-c", script], cwd=root, env={"HOME": str(home), "PATH": str(bindir), "DISTRO": "ubuntu", "LC_ALL": "C"}, capture_output=True, text=True, timeout=10, check=False)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            for token in ("WARN: uv at PATH is unusable", "ERROR: Failed to install uv", MANUAL_INSTALL_URL):
                self.assertIn(token, result.stdout)


if __name__ == "__main__":
    unittest.main()
