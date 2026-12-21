# SPDX-License-Identifier: Apache-2.0
"""Verify install_system_packages() probes rg and ffmpeg before trusting them.

These offline tests run the real install_system_packages() function in Bash
with stub rg/ffmpeg binaries and stub installers; nothing is downloaded or
installed.
"""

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
BASH = shutil.which("bash")

LOG_FUNCS = (
    'log_info() { printf "INFO: %s\\n" "$*"; }\n'
    'log_warn() { printf "WARN: %s\\n" "$*"; }\n'
    'log_success() { printf "SUCCESS: %s\\n" "$*"; }\n'
    'log_error() { printf "ERROR: %s\\n" "$*"; }\n'
    'show_manual_install_hint() { printf "HINT:%s\\n" "$1"; }\n'
    'prompt_yes_no() { printf "PROMPT:%s\\n" "$1"; return 1; }\n'
    'can_use_tty() { return 1; }\n'
)
STATE_PRINT = (
    'printf "STATE:HAS_RIPGREP=%s\\nSTATE:HAS_FFMPEG=%s\\n" "${HAS_RIPGREP:-}" "${HAS_FFMPEG:-}"\n'
)


def _bash_path(path: Path) -> str:
    """Spell *path* so Git Bash on Windows resolves it too."""
    text = path.as_posix()
    if os.name == "nt":
        return "/" + text[0].lower() + text[2:]
    return text


def _chmod_executable(path: Path) -> None:
    if os.name == "nt":
        # Python's chmod does not set a mode Git Bash's [ -x ] honours.
        chmod = shutil.which("chmod") or str(Path(BASH).parent / "chmod.exe")
        subprocess.run([chmod, "+x", str(path)], capture_output=True, check=False)
    else:
        path.chmod(0o755)


def _write_executable(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    _chmod_executable(path)


def _install_system_packages_function() -> str:
    source = SCRIPT.read_text(encoding="utf-8")
    start = source.index("install_system_packages() {")
    return source[start : source.index("\n}", start) + 2]


def _state(result: subprocess.CompletedProcess[str]) -> dict[str, str]:
    state: dict[str, str] = {}
    for line in result.stdout.splitlines():
        if line.startswith("STATE:"):
            key, _, value = line[6:].partition("=")
            state[key] = value
    return state


@unittest.skipUnless(BASH, "requires Bash")
class HermesRipgrepFfmpegProbeTest(unittest.TestCase):
    def _run(self, root: Path, *, os_name: str = "linux", distro: str = "unknown") -> tuple[subprocess.CompletedProcess[str], dict[str, str]]:
        """Run install_system_packages() with a curl-free, no-installer environment.

        DISTRO=unknown on Linux lands in the manual-hint tail once both
        probes fail; DISTRO=termux takes the pkg branch (pkg stub logs calls).
        """
        bindir, calls_log = root / "bin", root / "calls.log"
        if not bindir.exists():
            bindir.mkdir(parents=True)
        calls_log.write_text("", encoding="utf-8")
        for tool in ("awk",):
            located = shutil.which(tool)
            if located and not (bindir / tool).exists():
                _write_executable(bindir / tool, f'exec "{_bash_path(Path(located))}" "$@"\n')
        # Installer stubs record invocations instead of touching the system.
        for extra in (bindir / "pkg", bindir / "cargo"):
            if not extra.exists():
                _write_executable(extra, f'printf "%s %s\\n" "{extra.name}" "$*" >> "$CALLS_LOG"\nexit 1\n')
        for tool in ("rg", "ffmpeg"):
            stub = bindir / tool
            if not stub.exists():
                _write_executable(stub, f'printf "UNAVAILABLE:{tool}\\n" >&2\nexit 127\n')
        harness = (
            "set -e\n" + LOG_FUNCS + _install_system_packages_function()
            + f'\nOS="{os_name}"\nDISTRO="{distro}"\nIS_INTERACTIVE=false\n'
            + 'id() { if [ "$1" = "-u" ]; then echo 1000; else command id "$@"; fi; }\n'
            + 'sudo() { return 1; }\n'
            + 'pkg() { printf "pkg %s\\n" "$*" >> "$CALLS_LOG"; return 1; }\n'
            + 'cargo() { printf "cargo %s\\n" "$*" >> "$CALLS_LOG"; return 1; }\n'
            + f'CALLS_LOG="{_bash_path(calls_log)}"\nexport CALLS_LOG\nPATH="{_bash_path(bindir)}"\n'
            + "install_system_packages\n" + STATE_PRINT
        )
        env = {"HOME": _bash_path(root), "PATH": _bash_path(bindir), "LC_ALL": "C"}
        if os.name == "nt":
            # Git Bash needs the POSIX spelling; keep /usr/bin for coreutils
            # (printed by the STATE line via printf, a shell builtin).
            env["PATH"] = _bash_path(bindir) + ":/usr/bin:/bin"
            harness = harness.replace(
                f'PATH="{_bash_path(bindir)}"\n', f'PATH="{_bash_path(bindir)}:/usr/bin:/bin"\n'
            )
        result = subprocess.run(
            [BASH, "-s"], cwd=root, input=harness, text=True, env=env,
            capture_output=True, timeout=30, check=False,
        )
        state = _state(result)
        state["CALLS"] = calls_log.read_text(encoding="utf-8")
        return result, state

    def test_healthy_rg_and_ffmpeg_are_accepted_with_trimmed_version(self) -> None:
        with tempfile.TemporaryDirectory(prefix="hermes-rgff-ok-") as directory:
            root = Path(directory)
            bindir = root / "bin"
            bindir.mkdir()
            _write_executable(bindir / "rg", 'printf "ripgrep 14.1.1 \\r\\nsecond line\\n"\n')
            _write_executable(bindir / "ffmpeg", 'printf "  ffmpeg version 6.1.1 \\r\\nbuilt with\\n"\n')
            result, state = self._run(root)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("SUCCESS: ripgrep 14.1.1 found", result.stdout)
            self.assertIn("SUCCESS: ffmpeg 6.1.1 found", result.stdout)
            self.assertNotIn("WARN:", result.stdout)
            self.assertNotIn("HINT:", result.stdout)
            self.assertEqual((state.get("HAS_RIPGREP"), state.get("HAS_FFMPEG")), ("true", "true"))
            self.assertEqual(state.get("CALLS"), "")

    def test_broken_or_empty_rg_is_warned_and_install_attempted(self) -> None:
        cases = (
            ("nonzero_exit_127", 'echo "libpcre missing" >&2\nexit 127\n'),
            ("empty_stdout", "exit 0\n"),
            ("whitespace_only", 'printf "  \\t\\r\\n"\n'),
        )
        for label, body in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory(prefix="hermes-rg-bad-") as directory:
                root = Path(directory)
                bindir = root / "bin"
                bindir.mkdir()
                _write_executable(bindir / "rg", body)
                _write_executable(bindir / "ffmpeg", 'printf "ffmpeg version 6.1.1\\n"\n')
                result, state = self._run(root)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("WARN: ripgrep on PATH is unusable; installing...", result.stdout)
                self.assertIn("SUCCESS: ffmpeg 6.1.1 found", result.stdout)
                self.assertNotIn("SUCCESS: ripgrep", result.stdout)
                self.assertIn("HINT:ripgrep", result.stdout)
                self.assertNotIn("HINT:ffmpeg", result.stdout)
                self.assertNotIn("libpcre missing", result.stdout + result.stderr)
                self.assertEqual((state.get("HAS_RIPGREP"), state.get("HAS_FFMPEG")), ("false", "true"))

    def test_broken_or_empty_ffmpeg_is_warned_and_install_attempted(self) -> None:
        cases = (
            ("nonzero_exit_127", 'echo "cannot execute" >&2\nexit 127\n'),
            ("empty_stdout", "exit 0\n"),
            ("whitespace_only", 'printf "  \\t\\r\\n"\n'),
        )
        for label, body in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory(prefix="hermes-ffmpeg-bad-") as directory:
                root = Path(directory)
                bindir = root / "bin"
                bindir.mkdir()
                _write_executable(bindir / "rg", 'printf "ripgrep 14.1.1\\n"\n')
                _write_executable(bindir / "ffmpeg", body)
                result, state = self._run(root)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("WARN: ffmpeg on PATH is unusable; installing...", result.stdout)
                self.assertIn("SUCCESS: ripgrep 14.1.1 found", result.stdout)
                self.assertNotIn("SUCCESS: ffmpeg", result.stdout)
                self.assertIn("HINT:ffmpeg", result.stdout)
                self.assertNotIn("HINT:ripgrep", result.stdout)
                self.assertNotIn("cannot execute", result.stdout + result.stderr)
                self.assertEqual((state.get("HAS_RIPGREP"), state.get("HAS_FFMPEG")), ("true", "false"))

    def test_broken_rg_ffmpeg_trigger_pkg_install_on_termux(self) -> None:
        with tempfile.TemporaryDirectory(prefix="hermes-rgff-termux-") as directory:
            root = Path(directory)
            bindir = root / "bin"
            bindir.mkdir()
            _write_executable(bindir / "rg", 'exit 127\n')
            _write_executable(bindir / "ffmpeg", "exit 0\n")
            result, state = self._run(root, distro="termux")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("WARN: ripgrep on PATH is unusable; installing...", result.stdout)
            self.assertIn("WARN: ffmpeg on PATH is unusable; installing...", result.stdout)
            calls = state.get("CALLS", "")
            self.assertIn("pkg install -y", calls)
            self.assertIn("ripgrep", calls)
            self.assertIn("ffmpeg", calls)

    def test_ffmpeg_without_third_field_still_reports_first_line(self) -> None:
        cases = (
            # Existing package-prompt fixtures emit "fake 1.0" and expect the tool
            # to count as present; without a third field the first line is shown.
            ("two_fields", 'printf "fake 1.0\\n"\n', "fake 1.0"),
            ("padded_crlf", 'printf "  ffmpeg 7 \\r\\nbuilt with\\n"\n', "ffmpeg 7"),
        )
        for label, body, expected in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory(prefix="hermes-rgff-short-") as directory:
                root = Path(directory)
                bindir = root / "bin"
                bindir.mkdir()
                _write_executable(bindir / "rg", 'printf "ripgrep 14.1.1\\n"\n')
                _write_executable(bindir / "ffmpeg", body)
                result, state = self._run(root)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("SUCCESS: ripgrep 14.1.1 found", result.stdout)
                self.assertIn(f"SUCCESS: ffmpeg {expected} found", result.stdout)
                self.assertNotIn("WARN:", result.stdout)
                self.assertEqual((state.get("HAS_RIPGREP"), state.get("HAS_FFMPEG")), ("true", "true"))


if __name__ == "__main__":
    unittest.main()
