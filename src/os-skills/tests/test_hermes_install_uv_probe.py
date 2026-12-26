# SPDX-License-Identifier: Apache-2.0
"""Offline regression tests for uv usability probing and fallback in install_uv()."""

from __future__ import annotations

import os, shutil, subprocess, sys, tempfile, unittest
from pathlib import Path

sys.dont_write_bytecode = True
SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"
MANUAL_INSTALL_URL = "https://docs.astral.sh/uv/getting-started/installation/"


def _setup_bin(bindir: Path, tools: tuple[str, ...] = ("sh", "mkdir", "chmod", "cat")) -> None:
    bindir.mkdir(parents=True, exist_ok=True)
    for tool in tools:
        resolved = shutil.which(tool)
        if resolved and not (bindir / tool).exists():
            (bindir / tool).symlink_to(resolved)


def _write_exec(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(0o755)


@unittest.skipUnless(os.name == "posix" and Path("/bin/bash").is_file(), "POSIX bash required")
class HermesInstallUvProbeTest(unittest.TestCase):
    def _run_install_uv(
        self, *, path_uv: str | None = None, local_uv: str | None = None, cargo_uv: str | None = None,
        local_uv_dir: bool = False, curl_body: str = 'echo "unexpected curl" >&2\nexit 99\n', home_name: str = "home",
    ) -> tuple[subprocess.CompletedProcess[str], dict[str, str], list[str], Path, Path]:
        source = SCRIPT.read_text(encoding="utf-8")
        function = source[source.index("install_uv() {") : source.index("\n}", source.index("install_uv() {")) + 2]
        with tempfile.TemporaryDirectory(prefix="hermes-uv-probe-") as directory:
            root, home, bindir = Path(directory), Path(directory) / home_name, Path(directory) / "bin"
            calls_log = root / "curl_calls.log"
            home.mkdir(parents=True, exist_ok=True)
            calls_log.write_text("", encoding="utf-8")
            _setup_bin(bindir)
            if path_uv is not None: _write_exec(bindir / "uv", path_uv)
            if local_uv_dir: (home / ".local/bin/uv").mkdir(parents=True, exist_ok=True)
            elif local_uv is not None: _write_exec(home / ".local/bin/uv", local_uv)
            if cargo_uv is not None: _write_exec(home / ".cargo/bin/uv", cargo_uv)
            _write_exec(bindir / "curl", 'printf "%s\\n" "$*" >> "$CURL_CALLS_LOG"\n' + curl_body)
            harness = (
                'set -e\nlog_info() { printf "INFO: %s\\n" "$*"; }; log_warn() { printf "WARN: %s\\n" "$*"; }\n'
                'log_success() { printf "SUCCESS: %s\\n" "$*"; }; log_error() { printf "ERROR: %s\\n" "$*"; }\n'
                f'{function}\ninstall_uv\nprintf "STATE:UV_CMD=%s\\nSTATE:UV_VERSION=%s\\n" "${{UV_CMD:-}}" "${{UV_VERSION:-}}"\n'
            )
            env = {"HOME": str(home), "PATH": str(bindir), "DISTRO": "ubuntu", "CURL_CALLS_LOG": str(calls_log), "LC_ALL": "C"}
            result = subprocess.run(["/bin/bash", "-c", harness], cwd=root, env=env, capture_output=True, text=True, timeout=10, check=False)
            state = dict(line[6:].split("=", 1) for line in result.stdout.splitlines() if line.startswith("STATE:"))
            return result, state, calls_log.read_text(encoding="utf-8").splitlines(), bindir, home

    def test_broken_path_uv_falls_through_under_errexit_to_local_bin(self) -> None:
        for label, bad_path_uv, home_name in (("exit_127", 'echo "missing shared lib" >&2\nexit 127\n', "home"), ("empty_stdout", "exit 0\n", "home"), ("whitespace_cr", 'printf "   \\t\\r\\n"\nexit 0\n', "spaced home")):
            with self.subTest(case=label):
                result, state, calls, _, home = self._run_install_uv(path_uv=bad_path_uv, local_uv='printf "  uv 0.9.4 \\r\\nextra\\n"\n', home_name=home_name)
                self.assertEqual((result.returncode, calls, state.get("UV_CMD"), state.get("UV_VERSION")), (0, [], str(home / ".local/bin/uv"), "uv 0.9.4"), result.stdout + result.stderr)
                self.assertTrue("WARN: uv at PATH is unusable" in result.stdout and "SUCCESS: uv found at ~/.local/bin (uv 0.9.4)" in result.stdout, result.stdout)

    def test_broken_or_directory_local_uv_falls_through_to_cargo_bin(self) -> None:
        for label, kwargs in (("broken_local", {"local_uv": 'echo "Exec format error" >&2\nexit 126\n'}), ("empty_local", {"local_uv": 'printf "\\r\\n"\nexit 0\n'}), ("directory_local", {"local_uv_dir": True})):
            with self.subTest(case=label):
                result, state, calls, _, home = self._run_install_uv(cargo_uv='echo "uv 0.9.5"\n', **kwargs)
                self.assertEqual((result.returncode, calls, state.get("UV_CMD"), state.get("UV_VERSION")), (0, [], str(home / ".cargo/bin/uv"), "uv 0.9.5"), result.stdout + result.stderr)
                self.assertTrue("WARN:" in result.stdout and "SUCCESS: uv found at ~/.cargo/bin (uv 0.9.5)" in result.stdout, result.stdout)

    def test_broken_path_uv_without_fallbacks_runs_curl_installer_and_verifies_result(self) -> None:
        curl_body = 'cat <<"EOF"\nmkdir -p "$HOME/.local/bin"\nprintf \'#!/bin/sh\\nprintf "  uv 0.9.6 \\r\\n"\\n\' > "$HOME/.local/bin/uv"\nchmod +x "$HOME/.local/bin/uv"\nEOF\n'
        for label, bad_path_uv in (("exit_127", "exit 127\n"), ("whitespace_only", 'printf " \\t \\r\\n"\n')):
            with self.subTest(case=label):
                result, state, calls, _, home = self._run_install_uv(path_uv=bad_path_uv, curl_body=curl_body)
                self.assertEqual((result.returncode, calls, state.get("UV_CMD"), state.get("UV_VERSION")), (0, ["--proto =https --proto-redir =https -LsSf https://astral.sh/uv/install.sh"], str(home / ".local/bin/uv"), "uv 0.9.6"), result.stdout + result.stderr)
                self.assertTrue("WARN: uv at PATH is unusable" in result.stdout and "SUCCESS: uv installed (uv 0.9.6)" in result.stdout, result.stdout)

    def test_downloaded_unusable_uv_emits_error_and_manual_url_instead_of_silent_abort(self) -> None:
        for label, downloaded_uv in (("nonzero_exit_127", 'echo "cannot execute binary" >&2; exit 127'), ("empty_stdout", "exit 0"), ("whitespace_stdout", 'printf "   \\t\\r\\n"')):
            with self.subTest(case=label):
                curl_body = f'cat <<"EOF"\nmkdir -p "$HOME/.local/bin"\nprintf \'#!/bin/sh\\n{downloaded_uv}\\n\' > "$HOME/.local/bin/uv"\nchmod +x "$HOME/.local/bin/uv"\nEOF\n'
                result, _, calls, _, _ = self._run_install_uv(curl_body=curl_body)
                self.assertEqual((result.returncode, calls), (1, ["--proto =https --proto-redir =https -LsSf https://astral.sh/uv/install.sh"]), result.stdout + result.stderr)
                self.assertTrue("ERROR: uv was installed but no usable uv binary could be executed" in result.stdout and MANUAL_INSTALL_URL in result.stdout and "SUCCESS: uv installed" not in result.stdout, result.stdout)

    def test_healthy_path_uv_and_full_script_entrypoint_fallback(self) -> None:
        for label, path_uv, expected_ver in (("plain", 'echo "uv 0.9.7"\n', "uv 0.9.7"), ("crlf_multiline", 'printf "  uv 0.9.8 \\r\\nnotice\\n"\n', "uv 0.9.8")):
            with self.subTest(case=f"path_{label}"):
                result, state, calls, bindir, _ = self._run_install_uv(path_uv=path_uv, local_uv='echo "unexpected fallback" >&2\nexit 88\n')
                self.assertEqual((result.returncode, calls, state.get("UV_CMD"), state.get("UV_VERSION")), (0, [], str(bindir / "uv"), expected_ver), result.stdout + result.stderr)
                self.assertTrue("WARN:" not in result.stdout and f"SUCCESS: uv found ({expected_ver})" in result.stdout, result.stdout)
        with tempfile.TemporaryDirectory(prefix="hermes-uv-main-") as directory:
            root, home, bindir = Path(directory), Path(directory) / "home", Path(directory) / "bin"
            home.mkdir()
            _setup_bin(bindir, tools=("sh",))
            for path, body in ((bindir / "uname", "echo Darwin\n"), (bindir / "uv", "exit 127\n"), (home / ".local/bin/uv", 'echo "uv 0.9.9"\n')):
                _write_exec(path, body)
            bash_env = root / "bash-env"
            bash_env.write_text('set -T\ntrap \'if [[ "$BASH_COMMAND" == check_python ]]; then printf "ENTRYPOINT:UV_CMD=%s|UV_VERSION=%s\\n" "$UV_CMD" "$UV_VERSION"; exit 0; fi\' DEBUG\n', encoding="utf-8")
            result = subprocess.run(["/bin/bash", str(SCRIPT), "--skip-tokenless"], cwd=root, env={"BASH_ENV": str(bash_env), "HOME": str(home), "PATH": str(bindir), "LC_ALL": "C"}, capture_output=True, text=True, timeout=10, check=False)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn(f"ENTRYPOINT:UV_CMD={home / '.local/bin/uv'}|UV_VERSION=uv 0.9.9", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
