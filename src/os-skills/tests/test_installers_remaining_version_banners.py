#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Reject non-version output from the remaining installer runtime probes."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parents[1]
HERMES = ROOT / "ai/install-hermes/scripts/install.sh"
CLAUDE = ROOT / "ai/install-claude-code/scripts/install-claude-code.sh"
BASH = shutil.which("bash") or "/bin/bash"
RG_UNUSABLE = "ripgrep on PATH is not usable — will attempt installation"
FF_UNUSABLE = "ffmpeg on PATH is not usable — will attempt installation"


def _write_exec(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!{BASH}\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _setup_bin(bindir: Path, tools: tuple[str, ...] = ("sh", "mkdir", "chmod", "cat")) -> None:
    bindir.mkdir(parents=True, exist_ok=True)
    for tool in tools:
        resolved = shutil.which(tool)
        if resolved and not (bindir / tool).exists():
            (bindir / tool).symlink_to(resolved)


@unittest.skipUnless(os.name == "posix" and Path(BASH).is_file(), "POSIX bash required")
class HermesUvVersionBannerTests(unittest.TestCase):
    def _run_install_uv(self, *, path_uv: str | None = None, local_uv: str | None = None):
        source = HERMES.read_text(encoding="utf-8")
        function = source[
            source.index("install_uv() {") : source.index("\n}", source.index("install_uv() {")) + 2
        ]
        with tempfile.TemporaryDirectory(prefix="hermes-uv-banner-") as directory:
            root, home, bindir = Path(directory), Path(directory) / "home", Path(directory) / "bin"
            calls_log = root / "curl_calls.log"
            home.mkdir(parents=True, exist_ok=True)
            calls_log.write_text("", encoding="utf-8")
            _setup_bin(bindir)
            if path_uv is not None:
                _write_exec(bindir / "uv", path_uv)
            if local_uv is not None:
                _write_exec(home / ".local/bin/uv", local_uv)
            _write_exec(
                bindir / "curl",
                'printf "%s\\n" "$*" >> "$CURL_CALLS_LOG"\necho "unexpected curl" >&2\nexit 99\n',
            )
            harness = (
                'set -e\nlog_info() { printf "INFO: %s\\n" "$*"; }; log_warn() { printf "WARN: %s\\n" "$*"; }\n'
                'log_success() { printf "SUCCESS: %s\\n" "$*"; }; log_error() { printf "ERROR: %s\\n" "$*"; }\n'
                f"{function}\ninstall_uv\n"
                'printf "STATE:UV_CMD=%s\\nSTATE:UV_VERSION=%s\\n" "${UV_CMD:-}" "${UV_VERSION:-}"\n'
            )
            env = {
                "HOME": str(home),
                "PATH": str(bindir),
                "DISTRO": "ubuntu",
                "CURL_CALLS_LOG": str(calls_log),
                "LC_ALL": "C",
            }
            result = subprocess.run(
                [BASH, "-c", harness],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            state = dict(
                line[6:].split("=", 1)
                for line in result.stdout.splitlines()
                if line.startswith("STATE:")
            )
            return result, state, home, bindir

    def test_non_version_uv_banners_are_rejected_and_fall_back(self) -> None:
        for label, banner in (
            ("command_not_found", "uv: command not found"),
            ("fixture", "fixture"),
            ("trailing_text", "uv 0.9.4 extra"),
        ):
            with self.subTest(case=label):
                result, state, home, _ = self._run_install_uv(
                    path_uv=f'echo "{banner}"\n',
                    local_uv='echo "uv 0.9.4"\n',
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(state.get("UV_CMD"), str(home / ".local/bin/uv"))
                self.assertEqual(state.get("UV_VERSION"), "uv 0.9.4")
                self.assertIn("WARN: uv at PATH is unusable", result.stdout)

    def test_valid_uv_banners_are_accepted(self) -> None:
        for label, banner in (
            ("plain", "uv 0.9.7"),
            ("commit_suffix", "uv 0.5.11 (a1b2c3d 2024-12-01)"),
            ("prerelease", "uv 0.6.0-stub"),
        ):
            with self.subTest(case=label):
                result, state, _, bindir = self._run_install_uv(path_uv=f'echo "{banner}"\n')
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(state.get("UV_CMD"), str(bindir / "uv"))
                self.assertEqual(state.get("UV_VERSION"), banner)
                self.assertNotIn("WARN:", result.stdout)


@unittest.skipUnless(os.name == "posix" and Path(BASH).is_file(), "POSIX bash required")
class HermesBuildToolsVersionBannerTests(unittest.TestCase):
    def _run_syspkg(self, stubs: dict[str, str]) -> subprocess.CompletedProcess[str]:
        body = HERMES.read_text(encoding="utf-8").rstrip()
        self.assertTrue(body.endswith("main"), "install.sh must end with a bare main invocation")
        with tempfile.TemporaryDirectory(prefix="hermes-syspkg-banner-") as directory:
            root = Path(directory)
            bindir = root / "bin"
            bindir.mkdir()
            for tool in ("id", "cat", "printf", "echo", "chmod", "sh"):
                resolved = shutil.which(tool)
                if resolved and not (bindir / tool).exists():
                    (bindir / tool).symlink_to(resolved)
            for name, stub in stubs.items():
                _write_exec(bindir / name, stub)
            harness = (
                body[: -len("main")]
                + '\nOS="linux"\nDISTRO="alpine"\nIS_INTERACTIVE=false\n'
                + 'id() { if [ "$1" = "-u" ]; then echo 1000; else command id "$@"; fi; }\n'
                + "install_system_packages\n"
                + 'printf "PROBE_STATE:HAS_RIPGREP=%s|HAS_FFMPEG=%s\\n" "$HAS_RIPGREP" "$HAS_FFMPEG"\n'
            )
            return subprocess.run(
                [BASH, "-s"],
                cwd=root,
                input=harness,
                text=True,
                capture_output=True,
                env={"HOME": str(root), "PATH": str(bindir), "LC_ALL": "C"},
                timeout=15,
                check=False,
            )

    def test_non_version_rg_and_ffmpeg_banners_are_rejected(self) -> None:
        cases = (
            (
                "rg_command_not_found",
                "echo 'rg: command not found'",
                "echo 'ffmpeg: error while loading shared libraries'",
                "HAS_RIPGREP=false|HAS_FFMPEG=false",
                (RG_UNUSABLE, FF_UNUSABLE),
            ),
            (
                "ffmpeg_unknown",
                "echo 'ripgrep 14.1.0'",
                "echo 'ffmpeg version unknown'",
                "HAS_RIPGREP=true|HAS_FFMPEG=false",
                (FF_UNUSABLE,),
            ),
        )
        for label, rg_stub, ff_stub, state, warnings in cases:
            with self.subTest(case=label):
                result = self._run_syspkg({"rg": rg_stub + "\n", "ffmpeg": ff_stub + "\n"})
                combined = result.stdout + result.stderr
                self.assertEqual(result.returncode, 0, combined)
                self.assertIn(f"PROBE_STATE:{state}", result.stdout)
                for warning in warnings:
                    self.assertIn(warning, result.stdout)

    def test_valid_rg_and_ffmpeg_banners_are_accepted(self) -> None:
        cases = (
            ("standard", "echo 'ripgrep 14.1.0 (rev abc1234)'", "echo 'ffmpeg version 6.1.1 Copyright (c) 2000-2023'"),
            ("short_ffmpeg", "echo 'ripgrep 14.1.0'", "echo 'ffmpeg-6.1'"),
            ("git_ffmpeg", "echo 'ripgrep 14.1.0'", "echo 'ffmpeg version N-112345-gabcdef Copyright'"),
        )
        for label, rg_stub, ff_stub in cases:
            with self.subTest(case=label):
                result = self._run_syspkg({"rg": rg_stub + "\n", "ffmpeg": ff_stub + "\n"})
                combined = result.stdout + result.stderr
                self.assertEqual(result.returncode, 0, combined)
                self.assertIn("PROBE_STATE:HAS_RIPGREP=true|HAS_FFMPEG=true", result.stdout)
                self.assertNotIn("not usable", combined)


@unittest.skipUnless(os.name == "posix" and Path(BASH).is_file(), "POSIX bash required")
class ClaudeCliVersionBannerTests(unittest.TestCase):
    def _install(self, claude_body: str) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory(prefix="claude-banner-") as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            bindir = root / "bin"
            bindir.mkdir()
            for tool in ("bash", "cut", "env", "sed", "which"):
                (bindir / tool).symlink_to(shutil.which(tool))
            for tool in ("git", "tar", "gzip", "rpm"):
                _write_exec(bindir / tool, "exit 0\n")
            _write_exec(bindir / "curl", "exit 1\n")
            _write_exec(bindir / "node", '[[ "$*" == "--version" ]] || exit 91\necho v22.0.0\n')
            _write_exec(
                bindir / "npm",
                'case "$*" in\n'
                '  "config get prefix") printf "%s/.local\\n" "$HOME";;\n'
                '  "install -g @anthropic-ai/claude-code") exit 0;;\n'
                '  *) exit 92;;\nesac\n',
            )
            _write_exec(bindir / "claude", claude_body)
            return subprocess.run(
                [str(bindir / "bash"), str(CLAUDE), "--skip-tokenless"],
                env={"HOME": str(home), "PATH": str(bindir), "LC_ALL": "C"},
                cwd=root,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )

    def test_non_version_claude_banner_fails_the_version_check(self) -> None:
        result = self._install('[[ "$*" == "--version" ]] || exit 93\necho "claude: startup failed"\nexit 0\n')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Version check failed (unexpected output: claude: startup failed)", result.stdout)
        self.assertNotIn("Version check passed.", result.stdout)

    def test_valid_claude_banner_passes_the_version_check(self) -> None:
        result = self._install('[[ "$*" == "--version" ]] || exit 93\necho "2.0.30 (Claude Code)"\nexit 0\n')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("2.0.30 (Claude Code)", result.stdout)
        self.assertIn("Version check passed.", result.stdout)
        self.assertNotIn("Version check failed", result.stdout)


if __name__ == "__main__":
    unittest.main()
