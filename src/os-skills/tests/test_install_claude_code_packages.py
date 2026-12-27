# SPDX-License-Identifier: Apache-2.0
"""Run the Claude Code installer with an isolated package database and PATH."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai/install-claude-code/scripts/install-claude-code.sh"
)


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "bash required")
class ClaudeCodePackageTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.bin = self.home / ".local/bin"
        self.bin.mkdir(parents=True)
        for name in ("bash", "env"):
            (self.bin / name).symlink_to(shutil.which(name))
        for name in ("curl", "git", "tar", "gzip", "claude"):
            self.stub(name, "exit 0")
        self.stub("sudo", 'echo sudo >> "$HOME/log"\nexec "$@"')

    def stub(self, name: str, body: str) -> None:
        path = self.bin / name
        path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        path.chmod(0o755)

    def install(self, status: int = 0) -> list[str]:
        result = subprocess.run(
            ["bash", str(SCRIPT), "--skip-tokenless"],
            env={"HOME": str(self.home), "PATH": str(self.bin)},
            check=False,
            text=True,
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        return (self.home / "log").read_text().splitlines()

    def stub_debian(self, update_status: int = 0) -> None:
        self.stub(
            "dpkg-query",
            r"""echo "$3" >> "$HOME/log"
[ "$1" = -W ] && [ "$2" = '-f=${db:Status-Eflag} ${db:Status-Status}\n' ] || exit 2
case "$3" in
    git) [ -f "$HOME/missing" ] && exit 1 ;;
    tar) if [ -f "$HOME/badstate" ]; then echo 'ok half-configured'; exit 0; fi ;;
    gzip) if [ -f "$HOME/badstate" ]; then echo 'reinstreq installed'; exit 0; fi ;;
    libc6) if [ -f "$HOME/badstate" ]; then echo 'ok installed'; exit 1; fi ;;
    libstdc++6) if [ -f "$HOME/missing" ]; then echo 'ok config-files'; exit 0; fi ;;
esac
echo 'ok installed'""",
        )
        self.stub(
            "apt-get",
            'echo "$* ${DEBIAN_FRONTEND:-}" >> "$HOME/log"\n'
            f'if [ "$1" = update ]; then exit {update_status}; fi',
        )

    def _write_dpkg_status(self, statuses: dict[str, str]) -> Path:
        admindir = self.home / "dpkg-admin"
        # dpkg-query 1.19 scans updates/ even for a read-only query.
        (admindir / "updates").mkdir(parents=True, exist_ok=True)
        with (admindir / "status").open("w", encoding="utf-8") as status_file:
            for package, status_line in sorted(statuses.items()):
                status_file.write(
                    f"Package: {package}\n"
                    f"Status: {status_line}\n"
                    "Architecture: all\n"
                    "Version: 1.0\n"
                    "Maintainer: Test <test@example.org>\n"
                    "Description: test prerequisite\n\n"
                )
        return admindir

    def test_installed_debian_packages_skip_apt_and_sudo(self) -> None:
        self.stub_debian()
        self.assertCountEqual(
            self.install(), ["curl", "git", "tar", "gzip", "libc6", "libstdc++6"]
        )

    def test_debian_installs_only_absent_and_removed_packages(self) -> None:
        self.stub_debian()
        (self.home / "missing").touch()
        calls = self.install()
        self.assertEqual(calls.count("sudo"), 0 if os.geteuid() == 0 else 2)
        self.assertEqual(
            [line.strip() for line in calls if line.startswith(("update", "install"))],
            ["update noninteractive", "install -y git libstdc++6 noninteractive"],
        )

    def test_debian_reinstalls_incomplete_reinstreq_and_failed_queries(self) -> None:
        self.stub_debian()
        (self.home / "badstate").touch()
        calls = self.install()
        self.assertEqual(
            [line.strip() for line in calls if line.startswith(("update", "install"))],
            ["update noninteractive", "install -y tar gzip libc6 noninteractive"],
        )

    @unittest.skipUnless(shutil.which("dpkg-query"), "requires dpkg-query")
    def test_held_debian_packages_skip_apt_and_sudo(self) -> None:
        admindir = self._write_dpkg_status(
            {
                "curl": "install ok installed",
                "git": "install ok installed",
                "tar": "install ok installed",
                "gzip": "install ok installed",
                "libc6": "hold ok installed",
                "libstdc++6": "hold ok installed",
            }
        )
        self.stub(
            "dpkg-query",
            f'echo "$3" >> "$HOME/log"\n'
            f'exec "{shutil.which("dpkg-query")}" --admindir="{admindir}" "$@"',
        )
        self.stub(
            "apt-get",
            'echo "$* ${DEBIAN_FRONTEND:-}" >> "$HOME/log"\nexit 1',
        )
        self.assertCountEqual(
            self.install(), ["curl", "git", "tar", "gzip", "libc6", "libstdc++6"]
        )

    @unittest.skipUnless(shutil.which("dpkg-query"), "requires dpkg-query")
    def test_held_broken_debian_packages_are_still_flagged(self) -> None:
        admindir = self._write_dpkg_status(
            {
                "curl": "install ok installed",
                "git": "hold ok half-configured",
                "tar": "install ok installed",
                "gzip": "install ok installed",
                "libc6": "hold ok installed",
                "libstdc++6": "hold reinstreq installed",
            }
        )
        self.stub(
            "dpkg-query",
            f'echo "$3" >> "$HOME/log"\n'
            f'exec "{shutil.which("dpkg-query")}" --admindir="{admindir}" "$@"',
        )
        self.stub(
            "apt-get",
            'echo "$* ${DEBIAN_FRONTEND:-}" >> "$HOME/log"',
        )
        calls = self.install()
        self.assertEqual(
            [line.strip() for line in calls if line.startswith(("update", "install"))],
            ["update noninteractive", "install -y git libstdc++6 noninteractive"],
        )

    @unittest.skipUnless(shutil.which("dpkg-query"), "requires dpkg-query")
    def test_multiarch_checks_only_native_runtimes(self) -> None:
        self.stub("dpkg", '[ "$1" = --print-architecture ] && echo amd64')
        admindir = self._write_dpkg_status(
            {name: "install ok installed" for name in ("curl", "git", "tar", "gzip")}
        )
        self.stub(
            "dpkg-query",
            f'echo "$3" >> "$HOME/log"\n'
            f'exec "{shutil.which("dpkg-query")}" --admindir="{admindir}" "$@"',
        )
        self.stub("apt-get", 'echo "$*" >> "$HOME/log"')

        def runtime(package: str, arch: str, status: str) -> str:
            return (
                f"Package: {package}\nArchitecture: {arch}\nStatus: {status}\n"
                "Multi-Arch: same\nVersion: 1.0\nMaintainer: Test <test@example.org>\n"
                "Description: test runtime\n\n"
            )

        with (admindir / "status").open("a", encoding="utf-8") as stream:
            for package in ("libc6", "libstdc++6"):
                stream.write(runtime(package, "i386", "install ok installed"))
            stream.write(runtime("libc6", "amd64", "hold ok installed"))

        # Two rows for libc6, but only the foreign copy of libstdc++6.
        calls = self.install()
        self.assertEqual(
            [line for line in calls if line.startswith(("update", "install"))],
            ["update", "install -y libstdc++6"],
        )
        (self.home / "log").unlink()
        with (admindir / "status").open("a", encoding="utf-8") as stream:
            stream.write(runtime("libstdc++6", "amd64", "install ok installed"))
        self.assertCountEqual(
            self.install(),
            ["curl", "git", "tar", "gzip", "libc6:amd64", "libstdc++6:amd64"],
        )

    def test_failed_update_stops_before_install(self) -> None:
        self.stub_debian(update_status=42)
        (self.home / "missing").touch()
        self.assertEqual(self.install(status=42)[-1], "update noninteractive")

    def test_rpm_uses_dnf_or_yum(self) -> None:
        self.stub("rpm", 'echo "$*" >> "$HOME/log"\n[ "$*" = "-q glibc" ]')
        for manager in ("dnf", "yum"):
            with self.subTest(manager=manager):
                self.stub(manager, f'echo "{manager} $*" >> "$HOME/log"')
                self.assertEqual(
                    [line for line in self.install() if line != "sudo"],
                    ["-q glibc", "-q libstdc++", f"{manager} install -y libstdc++"],
                )
                (self.bin / manager).unlink()
                (self.home / "log").unlink()

    def test_help_and_unknown_options_skip_package_checks_and_sudo(self) -> None:
        self.stub_debian()
        (self.home / "missing").touch()
        for args, expected_rc in ((["--help"], 0), (["--unknown-flag"], 2)):
            with self.subTest(args=args):
                result = subprocess.run(
                    ["bash", str(SCRIPT), *args],
                    env={"HOME": str(self.home), "PATH": str(self.bin)},
                    check=False,
                    text=True,
                    capture_output=True,
                    timeout=10,
                )
                self.assertEqual(result.returncode, expected_rc, result.stdout + result.stderr)
                self.assertFalse(
                    (self.home / "log").exists(),
                    "help or invalid CLI arguments must not invoke dpkg-query, apt-get, or sudo",
                )
