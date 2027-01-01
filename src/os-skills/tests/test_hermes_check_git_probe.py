# SPDX-License-Identifier: Apache-2.0
"""Regression tests verifying Hermes install.sh check_git() probes git --version safely."""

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


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _make_isolated_bin_dir(tmpdir: str) -> Path:
    """Create an isolated PATH directory containing required utilities but excluding real git."""
    bin_dir = Path(tmpdir) / "bin"
    bin_dir.mkdir()
    for tool in ("awk", "printf", "echo", "cat", "chmod"):
        resolved = shutil.which(tool)
        if resolved and not (bin_dir / tool).exists():
            (bin_dir / tool).symlink_to(resolved)
    return bin_dir


def _write_fake_pkg(bin_dir: Path, git_body: str, exit_code: int) -> None:
    git_path = bin_dir / "git"
    _write_executable(
        bin_dir / "pkg",
        f"#!/bin/sh\ncat > {str(git_path)!r} <<'EOF'\n#!/bin/sh\n{git_body}\nEOF\nchmod +x {str(git_path)!r}\nexit {exit_code}\n",
    )


@unittest.skipUnless(BASH, "requires Bash")
class HermesCheckGitProbeTests(unittest.TestCase):
    """Verify check_git() rejects broken binaries, macOS Xcode CLT shims, and malformed output."""

    def _run_check_git(self, bin_dir: Path, *, os_name: str = "linux", distro: str = "ubuntu") -> subprocess.CompletedProcess[str]:
        source = SCRIPT.read_text(encoding="utf-8").rstrip()
        self.assertTrue(source.endswith("\nmain"), "install.sh must end with main invocation")
        harness = (
            source.removesuffix("main")
            + f'\nOS="{os_name}"\nDISTRO="{distro}"\nGIT_VERSION=""\n'
            + 'check_git\nprintf "PROBE_GIT_VERSION=%s\\n" "$GIT_VERSION"\n'
        )
        return subprocess.run(
            [BASH, "-s"], cwd=bin_dir.parent, input=harness, text=True, capture_output=True,
            env={"HOME": str(bin_dir.parent), "PATH": str(bin_dir)}, timeout=15, check=False,
        )

    def _assert_rejected(self, result: subprocess.CompletedProcess[str], *expected_tokens: str) -> None:
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertNotIn("PROBE_GIT_VERSION=", result.stdout)
        self.assertNotIn("Git  found", result.stdout)
        self.assertNotIn("Git  installed", result.stdout)
        self.assertIn("Please install Git:", result.stdout)
        for token in expected_tokens:
            self.assertIn(token, result.stdout)

    def test_valid_git_binary_reports_parsed_version_and_succeeds(self) -> None:
        cases = (
            ("standard linux", "git version 2.43.0\n", "2.43.0"),
            ("apple git", "git version 2.39.5 (Apple Git-154)\n", "2.39.5"),
            ("multiline wrapper", "git version 2.47.1\nextra-diagnostic-line\n", "2.47.1"),
        )
        for label, version_output, expected_version in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmpdir:
                bin_dir = _make_isolated_bin_dir(tmpdir)
                _write_executable(bin_dir / "git", f"#!/bin/sh\ncat <<'EOF'\n{version_output}EOF\nexit 0\n")
                result = self._run_check_git(bin_dir)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(f"Git {expected_version} found", result.stdout)
                self.assertIn(f"PROBE_GIT_VERSION={expected_version}", result.stdout)
                self.assertNotIn("Please install Git:", result.stdout)

    def test_macos_xcode_clt_shim_fails_with_macos_install_guidance(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bin_dir = _make_isolated_bin_dir(tmpdir)
            _write_executable(bin_dir / "git", "#!/bin/sh\necho 'xcode-select: note: No developer tools were found, requesting install.' >&2\nexit 1\n")
            result = self._run_check_git(bin_dir, os_name="macos", distro="macos")
            self.assertNotIn("found", result.stdout.lower())
            self._assert_rejected(result, "Git on PATH is not usable (git --version did not report a version)", "xcode-select --install", "brew install git")

    def test_broken_git_binary_on_linux_distros_prints_platform_guidance(self) -> None:
        distros = (
            ("ubuntu", "sudo apt update && sudo apt install git"),
            ("debian", "sudo apt update && sudo apt install git"),
            ("fedora", "sudo dnf install git"),
            ("arch", "sudo pacman -S git"),
            ("alpine", "Use your package manager to install git"),
        )
        for distro, expected_hint in distros:
            with self.subTest(distro=distro), tempfile.TemporaryDirectory() as tmpdir:
                bin_dir = _make_isolated_bin_dir(tmpdir)
                _write_executable(bin_dir / "git", "#!/bin/sh\necho 'git: error while loading shared libraries: libpcre2-8.so.0' >&2\nexit 127\n")
                result = self._run_check_git(bin_dir, os_name="linux", distro=distro)
                self._assert_rejected(result, "Git on PATH is not usable", expected_hint)

    def test_zero_exit_empty_or_malformed_git_version_is_rejected(self) -> None:
        cases = (("empty stdout", ""), ("whitespace only", "   \n"), ("missing version token", "git version\n"))
        for label, payload in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmpdir:
                bin_dir = _make_isolated_bin_dir(tmpdir)
                body = "#!/bin/sh\nexit 0\n" if not payload else f"#!/bin/sh\ncat <<'EOF'\n{payload}EOF\nexit 0\n"
                _write_executable(bin_dir / "git", body)
                result = self._run_check_git(bin_dir, os_name="linux", distro="ubuntu")
                self._assert_rejected(result, "Git on PATH is not usable")

    def test_missing_git_binary_reports_not_found_and_guidance(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            result = self._run_check_git(_make_isolated_bin_dir(tmpdir), os_name="linux", distro="ubuntu")
            self._assert_rejected(result, "Git not found", "sudo apt update && sudo apt install git")

    def test_termux_pkg_install_recovers_missing_or_broken_git(self) -> None:
        for initial_broken in (False, True):
            with self.subTest(initial_broken=initial_broken), tempfile.TemporaryDirectory() as tmpdir:
                bin_dir = _make_isolated_bin_dir(tmpdir)
                if initial_broken:
                    _write_executable(bin_dir / "git", "#!/bin/sh\nexit 1\n")
                _write_fake_pkg(bin_dir, "echo 'git version 2.46.0'", exit_code=0)
                result = self._run_check_git(bin_dir, os_name="android", distro="termux")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("Git 2.46.0 installed", result.stdout)
                self.assertIn("PROBE_GIT_VERSION=2.46.0", result.stdout)

    def test_termux_post_install_broken_git_or_pkg_failure_exits_with_guidance(self) -> None:
        for pkg_rc in (0, 1):
            with self.subTest(pkg_rc=pkg_rc), tempfile.TemporaryDirectory() as tmpdir:
                bin_dir = _make_isolated_bin_dir(tmpdir)
                _write_fake_pkg(bin_dir, "echo 'broken git binary' >&2\nexit 1", exit_code=pkg_rc)
                result = self._run_check_git(bin_dir, os_name="android", distro="termux")
                self._assert_rejected(result, "Git installation via pkg did not produce a usable git binary", "pkg install git")


if __name__ == "__main__":
    unittest.main()
