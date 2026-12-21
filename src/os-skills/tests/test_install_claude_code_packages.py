# SPDX-License-Identifier: Apache-2.0
"""Run the Claude Code installer with an isolated package database and PATH."""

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
[ "$1" = -W ] && [ "$2" = '-f=${Status}\n' ] || exit 2
case "$3" in
    git) [ -f "$HOME/missing" ] && exit 1 ;;
    libstdc++6) if [ -f "$HOME/missing" ]; then echo 'deinstall ok config-files'; exit 0; fi ;;
esac
echo 'install ok installed'""",
        )
        self.stub(
            "apt-get",
            'echo "$* ${DEBIAN_FRONTEND:-}" >> "$HOME/log"\n'
            f'if [ "$1" = update ]; then exit {update_status}; fi',
        )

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
