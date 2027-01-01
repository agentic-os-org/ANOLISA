# SPDX-License-Identifier: Apache-2.0
"""Regression tests verifying install_system_packages() probes rg and ffmpeg safely."""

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

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"
BASH = shutil.which("bash")
RG_UNUSABLE = "ripgrep on PATH is not usable — will attempt installation"
FF_UNUSABLE = "ffmpeg on PATH is not usable — will attempt installation"


def _make_bin_dir(root: Path, stubs: dict[str, str]) -> Path:
    bin_dir = root / "bin"
    bin_dir.mkdir()
    for tool in ("id", "cat", "printf", "echo", "chmod", "sh"):
        resolved = shutil.which(tool)
        if resolved and not (bin_dir / tool).exists():
            (bin_dir / tool).symlink_to(resolved)
    for name, body in stubs.items():
        path = bin_dir / name
        path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return bin_dir


@unittest.skipUnless(os.name == "posix" and BASH, "requires POSIX Bash")
class HermesSyspkgToolProbeTests(unittest.TestCase):
    """Verify install_system_packages() requires exit 0 and non-empty version output for rg and ffmpeg."""

    def _run_syspkg(self, bin_dir: Path, *, os_name: str = "linux", distro: str = "ubuntu", is_root: bool = False) -> subprocess.CompletedProcess[str]:
        body = SCRIPT.read_text(encoding="utf-8").rstrip()
        self.assertTrue(body.endswith("main"), "install.sh must end with a bare main invocation")
        uid = "0" if is_root else "1000"
        harness = (
            body[: -len("main")]
            + f'\nOS="{os_name}"\nDISTRO="{distro}"\nIS_INTERACTIVE=false\n'
            + f'id() {{ if [ "$1" = "-u" ]; then echo {uid}; else command id "$@"; fi; }}\n'
            + 'install_system_packages\nprintf "PROBE_STATE:HAS_RIPGREP=%s|HAS_FFMPEG=%s\\n" "$HAS_RIPGREP" "$HAS_FFMPEG"\n'
        )
        return subprocess.run(
            [BASH, "-s"], cwd=bin_dir.parent, input=harness, text=True, capture_output=True,
            env={"HOME": str(bin_dir.parent), "PATH": str(bin_dir), "LC_ALL": "C"}, timeout=15, check=False,
        )

    def _assert_tokens(self, res: subprocess.CompletedProcess[str], *, present: tuple[str, ...], absent: tuple[str, ...]) -> None:
        combined = res.stdout + res.stderr
        self.assertEqual(res.returncode, 0, combined)
        for token in present:
            self.assertIn(token, res.stdout)
        for token in absent:
            self.assertNotIn(token, combined)

    def test_broken_rg_and_ffmpeg_exit_127_do_not_leak_stderr_and_trigger_install(self) -> None:
        rg_err = "rg: error while loading shared libraries: libpcre2-8.so.0"
        ff_err = "ffmpeg: error while loading shared libraries: libavcodec.so.60"
        for is_root in (False, True):
            with self.subTest(is_root=is_root), tempfile.TemporaryDirectory() as tmp:
                root, apt_log = Path(tmp), Path(tmp) / "apt.log"
                stubs = {"rg": f"echo '{rg_err}' >&2\nexit 127\n", "ffmpeg": f"echo '{ff_err}' >&2\nexit 127\n"}
                if is_root:
                    stubs["apt"] = f'printf "%s\\n" "$*" >> "{apt_log}"\nexit 0\n'
                res = self._run_syspkg(_make_bin_dir(root, stubs), is_root=is_root)
                state = "PROBE_STATE:HAS_RIPGREP=true|HAS_FFMPEG=true" if is_root else "PROBE_STATE:HAS_RIPGREP=false|HAS_FFMPEG=false"
                extra = () if is_root else ("sudo apt install ripgrep", "sudo apt install ffmpeg")
                self._assert_tokens(res, present=(RG_UNUSABLE, FF_UNUSABLE, state, *extra), absent=(rg_err, ff_err, "✓  found", "✓ ffmpeg  found"))
                if is_root:
                    self.assertEqual(apt_log.read_text(encoding="utf-8").strip(), "install -y ripgrep ffmpeg")

    def test_empty_and_whitespace_crlf_version_outputs_are_rejected(self) -> None:
        for label, stub_body in (("empty", "exit 0\n"), ("spaces_crlf", 'printf "   \\r\\n"\nexit 0\n'), ("tabs_crlf", 'printf "\\t  \\r\\n  \\n"\nexit 0\n')):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                res = self._run_syspkg(_make_bin_dir(Path(tmp), {"rg": stub_body, "ffmpeg": stub_body}), is_root=False)
                self._assert_tokens(res, present=(RG_UNUSABLE, FF_UNUSABLE, "PROBE_STATE:HAS_RIPGREP=false|HAS_FFMPEG=false", "sudo apt install ripgrep", "sudo apt install ffmpeg"), absent=("✓  found", "✓ ffmpeg  found"))

    def test_mixed_healthy_rg_and_broken_ffmpeg_only_installs_ffmpeg(self) -> None:
        for is_root in (True, False):
            with self.subTest(is_root=is_root), tempfile.TemporaryDirectory() as tmp:
                root, apt_log = Path(tmp), Path(tmp) / "apt.log"
                stubs = {"rg": 'printf "ripgrep 14.1.0\\n-SIMD -AVX\\n"\nexit 0\n', "ffmpeg": 'echo "broken ffmpeg shim" >&2\nexit 127\n'}
                if is_root:
                    stubs["apt"] = f'printf "%s\\n" "$*" >> "{apt_log}"\nexit 0\n'
                res = self._run_syspkg(_make_bin_dir(root, stubs), is_root=is_root)
                state = "PROBE_STATE:HAS_RIPGREP=true|HAS_FFMPEG=true" if is_root else "PROBE_STATE:HAS_RIPGREP=true|HAS_FFMPEG=false"
                extra = () if is_root else ("sudo apt install ffmpeg",)
                self._assert_tokens(res, present=("ripgrep 14.1.0 found", FF_UNUSABLE, state, *extra), absent=(RG_UNUSABLE, "broken ffmpeg shim", "sudo apt install ripgrep"))
                if is_root:
                    self.assertEqual(apt_log.read_text(encoding="utf-8").strip(), "install -y ffmpeg")

    def test_mixed_broken_rg_and_healthy_ffmpeg_installs_rg_or_uses_cargo_fallback(self) -> None:
        for mode, expected_args in (("apt", "install -y ripgrep"), ("cargo", "install ripgrep")):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                root, cmd_log = Path(tmp), Path(tmp) / f"{mode}.log"
                stubs = {"rg": 'echo "broken rg shim" >&2\nexit 127\n', "ffmpeg": 'printf "ffmpeg version 6.1.1 Copyright (c) 2000-2023\\nbuilt with gcc\\n"\nexit 0\n', mode: f'printf "%s\\n" "$*" >> "{cmd_log}"\nexit 0\n'}
                res = self._run_syspkg(_make_bin_dir(root, stubs), is_root=(mode == "apt"))
                self._assert_tokens(res, present=("ffmpeg 6.1.1 found", RG_UNUSABLE, "PROBE_STATE:HAS_RIPGREP=true|HAS_FFMPEG=true"), absent=(FF_UNUSABLE, "broken rg shim"))
                self.assertEqual(cmd_log.read_text(encoding="utf-8").strip(), expected_args)

    def test_healthy_rg_and_ffmpeg_skip_package_install_and_support_short_banners(self) -> None:
        cases = (
            ("standard_crlf", '  ripgrep 14.1.0  \\r\\n-SIMD\\r\\n', 'ffmpeg version 6.1.1 Copyright\\r\\nbuilt with gcc\\n', "ripgrep 14.1.0 found", "ffmpeg 6.1.1 found"),
            ("short_ffmpeg_banner", 'ripgrep 14.1.1\\n', 'ffmpeg-6.1\\n', "ripgrep 14.1.1 found", "ffmpeg ffmpeg-6.1 found"),
        )
        for label, rg_out, ff_out, exp_rg, exp_ff in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                root, apt_log = Path(tmp), Path(tmp) / "apt.log"
                stubs = {"rg": f'printf "{rg_out}"\nexit 0\n', "ffmpeg": f'printf "{ff_out}"\nexit 0\n', "apt": f'printf "%s\\n" "$*" >> "{apt_log}"\nexit 1\n'}
                res = self._run_syspkg(_make_bin_dir(root, stubs), is_root=True)
                self._assert_tokens(res, present=(exp_rg, exp_ff, "PROBE_STATE:HAS_RIPGREP=true|HAS_FFMPEG=true"), absent=("not usable",))
                self.assertFalse(apt_log.exists(), "healthy tools must skip package installation")

    def test_macos_brew_and_termux_pkg_recover_unusable_tool_shims(self) -> None:
        platform_cases = (
            ("macos", "macos", "brew", 'printf " \\r\\n"\nexit 0\n', "install ripgrep ffmpeg"),
            ("android", "termux", "pkg", 'printf "ffmpeg version 7.0.1 Copyright\\n"\nexit 0\n', "install -y clang rust make pkg-config libffi openssl ripgrep"),
        )
        for os_name, distro, mgr, ff_body, expected_args in platform_cases:
            with self.subTest(distro=distro), tempfile.TemporaryDirectory() as tmp:
                root, mgr_log = Path(tmp), Path(tmp) / f"{mgr}.log"
                stubs = {"rg": "exit 127\n", "ffmpeg": ff_body, mgr: f'printf "%s\\n" "$*" >> "{mgr_log}"\nexit 0\n'}
                res = self._run_syspkg(_make_bin_dir(root, stubs), os_name=os_name, distro=distro)
                self._assert_tokens(res, present=("PROBE_STATE:HAS_RIPGREP=true|HAS_FFMPEG=true",), absent=("✓  found", "✓ ffmpeg  found"))
                self.assertEqual(mgr_log.read_text(encoding="utf-8").strip(), expected_args)


if __name__ == "__main__":
    unittest.main()
