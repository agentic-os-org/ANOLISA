#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Exercise kernel-dev installer overrides with isolated host and package data."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "devops/kernel-dev/scripts"
KERNEL = "6.8.0-test"
WARNING = "Not an Alinux4 system"
MANAGER = 'printf "%s\\n" "$*" >> calls\n'


@unittest.skipUnless(shutil.which("bash"), "requires Bash")
class TestInstallDepsOverrides(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        for tool in ("dirname", "env"):
            (self.bin / tool).symlink_to(shutil.which(tool))
        self.stub("uname", f'[ "$1" = -m ] && echo x86_64 || echo {KERNEL}')
        self.stub("dnf", MANAGER)
        self.calls = self.root / "calls"
        self.release = self.root / "os-release"
        self.release.write_text("ID=alinux\n", encoding="utf-8")
        self.default = self.root / "modules" / KERNEL / "build"
        self.default.mkdir(parents=True)
        (self.default / "Makefile").touch()

        shutil.copy(SCRIPTS / "packages.sh", self.root)
        source = (SCRIPTS / "install-deps.sh").read_text(encoding="utf-8")
        source = source.replace('[ "$EUID" -ne 0 ]', "false")
        source = source.replace("/etc/os-release", str(self.release))
        source = source.replace("/lib/modules/", str(self.root / "modules") + "/")
        self.script = self.root / "install-deps.sh"
        self.script.write_text(source, encoding="utf-8")

    def stub(self, name: str, body: str) -> None:
        tool = self.bin / name
        tool.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
        tool.chmod(0o755)

    def install(self, *args: str, **overrides: str) -> subprocess.CompletedProcess:
        self.calls.write_text("", encoding="utf-8")
        env = {"PATH": str(self.bin), "LC_ALL": "C", "HOME": str(self.root)}
        return subprocess.run(
            [shutil.which("bash"), str(self.script), *args],
            cwd=str(self.root),
            env={**env, **overrides},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            timeout=10,
        )

    def assert_incomplete(self, path: str, issue: str) -> None:
        proc = self.install(KERNEL_BUILD_DIR=path)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn(f"{issue}: {path}", proc.stdout)
        self.assertIn(f"{issue}:\n  {path}\n", proc.stdout)
        self.assertIn("Installation Incomplete", proc.stdout)
        self.assertNotIn("Installation Complete!", proc.stdout)
        self.assertNotIn("Kernel build directory verified", proc.stdout)

    def test_custom_tree_supersedes_unusable_default(self) -> None:
        (self.default / "Makefile").unlink()
        for name in ("out of tree", "--help", "build[1]*"):
            with self.subTest(name=name):
                tree = self.root / name
                tree.mkdir()
                (tree / "Makefile").touch()
                proc = self.install(KERNEL_BUILD_DIR=name)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn("Kernel build directory verified", proc.stdout)
                self.assertIn("Installation Complete!", proc.stdout)

    def test_working_symlinks_are_accepted(self) -> None:
        target = self.root / "headers"
        self.default.rename(target)
        link = self.root / "build"
        link.symlink_to(target)
        other = self.root / "separate"
        other.mkdir()
        (other / "Makefile").symlink_to(target / "Makefile")
        for tree in (link, other):
            with self.subTest(tree=tree):
                proc = self.install(KERNEL_BUILD_DIR=str(tree))
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn("Kernel build directory verified", proc.stdout)

    def test_missing_override_never_falls_back_to_installed_headers(self) -> None:
        for path in ("missing", str(self.root / "missing headers")):
            with self.subTest(path=path):
                self.assert_incomplete(path, "Kernel build directory not found")
                installs = self.calls.read_text(encoding="utf-8").splitlines()
                self.assertEqual(len(installs), 2)
                self.assertEqual(
                    installs[-1],
                    f"install -y kernel-devel-{KERNEL} kernel-headers-{KERNEL}",
                )

    def test_non_directory_targets(self) -> None:
        link = self.root / "release-link"
        link.symlink_to(self.release)
        for path in (self.release, link):
            with self.subTest(path=path):
                self.assert_incomplete(
                    str(path), "Kernel build path is not a directory"
                )

    def test_broken_build_links(self) -> None:
        for name, target in (("dangling", "absent"), ("cycle", "cycle")):
            with self.subTest(name=name):
                (self.root / name).symlink_to(target)
                self.assert_incomplete(name, "Kernel build directory symlink is broken")

    def test_makefile_must_be_a_regular_file(self) -> None:
        for name in ("missing", "directory"):
            with self.subTest(name=name):
                tree = self.root / name
                tree.mkdir()
                if name == "directory":
                    (tree / "Makefile").mkdir()
                self.assert_incomplete(
                    name, "Kernel build directory is missing Kbuild Makefile"
                )

    def test_broken_makefile_has_its_own_diagnostic(self) -> None:
        cases = (("relative", "missing"), ("absolute", self.root / "absent"))
        for name, target in cases:
            with self.subTest(name=name):
                tree = self.root / name
                tree.mkdir()
                (tree / "Makefile").symlink_to(target)
                self.assert_incomplete(
                    name, "Kernel build directory has a broken Kbuild Makefile symlink"
                )

    def test_directory_and_makefile_permissions(self) -> None:
        if os.geteuid() == 0:
            self.skipTest("root can bypass file permissions")
        tree = self.root / "restricted"
        tree.mkdir()
        makefile = tree / "Makefile"
        makefile.touch()
        cases = (
            (tree, 0o400, "Kernel build directory is not accessible"),
            (tree, 0o100, "Kernel build directory is not accessible"),
            (makefile, 0, "Kernel build directory Kbuild Makefile is not readable"),
        )
        for path, mode, issue in cases:
            with self.subTest(path=path, mode=mode):
                original = path.stat().st_mode
                try:
                    path.chmod(mode)
                    self.assert_incomplete(str(tree), issue)
                finally:
                    path.chmod(original)

    def test_warnings_and_summary_print_escapes_literally(self) -> None:
        for path in (r"build\c-tail", r"build\nline", r"\033[31m%s"):
            with self.subTest(path=path):
                self.assert_incomplete(path, "Kernel build directory not found")

    def test_empty_and_unset_paths_use_the_same_defaults(self) -> None:
        self.release.write_text("ID=ubuntu\n", encoding="utf-8")
        self.default.rename(self.root / "unused")
        for env in ({}, {"KERNEL_BUILD_DIR": "", "OS_RELEASE_FILE": ""}):
            with self.subTest(env=env):
                proc = self.install(**env)
                self.assertEqual(proc.returncode, 1)
                self.assertIn(WARNING, proc.stdout)
                self.assertIn(
                    f"Kernel build directory not found: {self.default}", proc.stdout
                )

    def test_alinux_override_suppresses_warning_from_default_identity(self) -> None:
        self.release.write_text("ID=ubuntu\n", encoding="utf-8")
        cases = (("os release", 'ID="alinux"'), ("-id", "ID_LIKE=alnx4\n"))
        for name, content in cases:
            with self.subTest(name=name):
                (self.root / name).write_text(content, encoding="utf-8")
                proc = self.install(OS_RELEASE_FILE=name)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertNotIn(WARNING, proc.stdout)

    def test_non_alinux_override_uses_existing_identity_rules(self) -> None:
        release = self.root / "other"
        for content in ("# alinux\nID=debian\n", "ID=alinux\nID=almalinux\n"):
            with self.subTest(content=content):
                release.write_text(content, encoding="utf-8")
                proc = self.install(OS_RELEASE_FILE=str(release))
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn(WARNING, proc.stdout)
                self.assertIn("Installation Complete!", proc.stdout)

    def test_unavailable_release_warns_without_using_host_identity(self) -> None:
        for name in ("absent", "modules"):
            with self.subTest(name=name):
                proc = self.install(OS_RELEASE_FILE=name)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn(WARNING, proc.stdout)
                calls = self.calls.read_text(encoding="utf-8")
                self.assertIn(f"kernel-devel-{KERNEL}", calls)

    def test_both_paths_accept_multibyte_utf8_in_c_locale(self) -> None:
        self.default.rename(self.root / "unused")
        for name in ("内核", "café", "€"):
            with self.subTest(name=name):
                tree = self.root / name
                tree.mkdir()
                (tree / "Makefile").touch()
                release = tree / "os-release"
                release.write_text("ID=debian\n", encoding="utf-8")
                proc = self.install(
                    KERNEL_BUILD_DIR=str(tree), OS_RELEASE_FILE=str(release)
                )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn(WARNING, proc.stdout)
                self.assertIn("Installation Complete!", proc.stdout)

    def test_apt_skips_rpm_warning_and_keeps_running_kernel_headers(self) -> None:
        self.stub("apt-get", MANAGER)
        self.stub("dpkg-query", "exit 0")
        for name in ("absent", "modules"):
            with self.subTest(name=name):
                proc = self.install(OS_RELEASE_FILE=name, KERNEL_BUILD_DIR="absent")
                self.assertEqual(proc.returncode, 1)
                self.assertNotIn(WARNING, proc.stdout)
                self.assertIn(
                    f"Install the matching kernel packages (linux-headers-{KERNEL})",
                    proc.stdout,
                )
                calls = self.calls.read_text(encoding="utf-8").splitlines()
                self.assertEqual(calls[0], "update")
                self.assertEqual(calls[-1], f"install -y linux-headers-{KERNEL}")

    def test_kernel_package_can_populate_override_during_install(self) -> None:
        self.default.rename(self.root / "unused")
        self.stub(
            "dnf",
            MANAGER
            + 'case "$3" in kernel-devel-*) : > "$KERNEL_BUILD_DIR/Makefile" ;; esac',
        )
        for name in ("new build", "new-headers"):
            with self.subTest(name=name):
                tree = self.root / name
                tree.mkdir()
                proc = self.install(KERNEL_BUILD_DIR=name)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertTrue((tree / "Makefile").is_file())
                self.assertIn("Kernel build directory verified", proc.stdout)

    def test_package_failure_precedes_missing_override(self) -> None:
        for package, code in (("gcc", 42), (f"kernel-devel-{KERNEL}", 23)):
            with self.subTest(package=package):
                self.stub("dnf", MANAGER + f'[ "$3" != "{package}" ] || exit {code}')
                proc = self.install(KERNEL_BUILD_DIR="missing")
                self.assertEqual(proc.returncode, code)
                self.assertIn("failed to install", proc.stderr)
                self.assertNotIn("Verifying installation", proc.stdout)

    def assert_rejected(self, path: str) -> None:
        proc = self.install(OS_RELEASE_FILE=path)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn(
            "OS_RELEASE_FILE path must not contain newlines or control characters",
            proc.stderr,
        )
        self.assertNotIn("rejected", proc.stdout + proc.stderr)
        self.assertNotIn("Installing common dependencies", proc.stdout)
        self.assertEqual(self.calls.read_bytes(), b"")

    def test_os_release_c0_del_and_trailing_newline_are_rejected_before_install(self) -> None:
        for char in ("\x01", "\t", "\n", "\r", "\x1b", "\x1f", "\x7f"):
            with self.subTest(char=char):
                self.assert_rejected("rejected" + char)

    def test_os_release_utf8_c1_controls_are_rejected_inside_paths(self) -> None:
        for char in ("\u0080", "\u009b", "\u009f"):
            with self.subTest(char=char):
                self.assert_rejected("rejected" + char + "tail")

    def test_os_release_raw_c1_and_invalid_utf8_never_reach_diagnostics(self) -> None:
        for raw in (b"\x80", b"\x9b", b"\xff", b"\xe2\x82", b"\xc0\xaf"):
            with self.subTest(raw=raw):
                self.assert_rejected(os.fsdecode(b"rejected" + raw))

    def test_invalid_os_release_stops_apt_before_index_update(self) -> None:
        self.stub("apt-get", MANAGER)
        self.stub("dpkg-query", "exit 0")
        self.assert_rejected("rejected\nsecond line")

    def test_help_and_usage_errors_take_precedence_over_paths(self) -> None:
        for flag, code in (("--help", 0), ("--unknown", 2)):
            with self.subTest(flag=flag):
                proc = self.install(
                    flag, KERNEL_BUILD_DIR="bad\n", OS_RELEASE_FILE="bad\r"
                )
                self.assertEqual(proc.returncode, code)
                self.assertIn("Usage:", proc.stdout + proc.stderr)
                self.assertNotIn("control characters", proc.stderr)
                self.assertEqual(self.calls.read_bytes(), b"")


if __name__ == "__main__":
    unittest.main()
