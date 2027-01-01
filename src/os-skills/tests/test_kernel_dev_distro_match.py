#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Offline os-release matching and RPM entry point tests for kernel-dev."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "devops" / "kernel-dev" / "scripts"
PACKAGES = SCRIPTS / "packages.sh"
BASH = shutil.which("bash")


@unittest.skipUnless(BASH, "requires bash")
class DistroMatchTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.release = self.root / "os-release"
        self.env = {"PATH": str(self.root), "LC_ALL": "C"}

    def run_bash(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [BASH, "--noprofile", "--norc", *args],
            cwd=self.root,
            env=self.env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
        )

    def run_matcher(self, command: str) -> subprocess.CompletedProcess[str]:
        script = 'source "$1"; ' + command
        return self.run_bash(
            "-eu", "-c", script, "bash", str(PACKAGES), str(self.release)
        )

    def check_release(self, content: str, *, matches: bool) -> None:
        with self.subTest(content=content):
            self.release.write_bytes(content.encode("utf-8"))
            result = self.run_matcher('is_alinux_os_release "$2"')
            self.assertEqual(result.stderr, "")
            self.assertEqual(result.stdout, "")
            self.assertEqual(result.returncode, 0 if matches else 1)

    def test_almalinux_identity_fields(self) -> None:
        for line in (
            "ID=almalinux",
            'NAME="AlmaLinux"',
            'PRETTY_NAME="AlmaLinux 9.5"',
            'ID_LIKE="rhel almalinux fedora"',
            "VARIANT=AlmaLinux",
            "VARIANT_ID=almalinux",
            'CPE_NAME="cpe:/o:almalinux:almalinux:9"',
        ):
            self.check_release(line, matches=False)

    def test_exact_ids_and_numeric_versions(self) -> None:
        ids = ("alinux", "alnx", "Alinux4", "alnx4", '"ALNX4.0"', "'AlInUx4.1.2'")
        for value in ids:
            self.check_release(f"ID={value}\n", matches=True)

    def test_other_distros_and_partial_ids(self) -> None:
        others = ("rocky", "centos", "ubuntu", "debian", "unknown", "")
        partial = ("xalnx4", "alinuxbox", "not-alinux", "alinux-clone", "my_alnx")
        malformed = ("alnx4rc1", "alinux4.0beta", "alnx4.", "test.alinux", "alinux4..2")
        for value in others + partial + malformed:
            self.check_release(f'ID="{value}"\n', matches=False)

    def test_id_like_is_a_list_of_whole_ids(self) -> None:
        for value in ("rhel alinux", "ALNX4 debian", "rhel\talnx4.0  fedora"):
            self.check_release(f'ID=custom\nID_LIKE="{value}"', matches=True)
        for value in ("fedora rhel", "not-alinux alnx-test", "xalnx4 alinuxbox"):
            self.check_release(f"ID_LIKE='{value}'", matches=False)

    def test_display_names_variants_and_cpe_components(self) -> None:
        for line in (
            "NAME='Alinux 4'",
            "NAME=\"Linux 'ALNX' Edition\"",
            'PRETTY_NAME="Alibaba Cloud Linux (alinux) 4.0"',
            'PRETTY_NAME="Alinux-compatible"',
            'NAME="[Alinux] 4"',
            'NAME="Alinux, 4"',
            'PRETTY_NAME="Alinux/4"',
            'VARIANT="Cloud-ALNX4"',
            "VARIANT_ID=alnx4",
            'CPE_NAME="cpe:/o:vendor:alnx:4"',
        ):
            self.check_release(line, matches=True)
        for line in (
            "NAME=AlinuxBox",
            "NAME=my_alnx",
            "VARIANT_ID=my-alnx",
            "CPE_NAME=cpe:/o:xalnx:4",
        ):
            self.check_release(line, matches=False)

    def test_strong_identity_fields_take_precedence_over_display_names(self) -> None:
        for content in (
            'ID=almalinux\nPRETTY_NAME="AlmaLinux (Alinux-compatible)"\n',
            'ID=rocky\nNAME="Alinux 4"\n',
            'ID=almalinux\nNAME="Alinux 4"\n',
            'VARIANT_ID=almalinux\nPRETTY_NAME="Alinux 4"\n',
            'CPE_NAME="cpe:/o:almalinux:almalinux:9"\nNAME="Alinux 4"\n',
        ):
            self.check_release(content, matches=False)
        for content in (
            'ID=alinux\nPRETTY_NAME="Ubuntu"\n',
            'ID_LIKE="rhel alinux"\nNAME="Other"\n',
            'ID=almalinux\nID_LIKE="rhel alinux"\n',
            'ID=\nNAME="Alinux 4"\n',
            'ID=""\nNAME="Alinux 4"\n',
        ):
            self.check_release(content, matches=True)

    def test_only_final_assignments_count_per_key(self) -> None:
        self.check_release("ID=rocky\r\n  ID='Alinux4'  \r\n", matches=True)
        self.check_release("ID=alnx\nID=ubuntu", matches=False)
        self.check_release('ID_LIKE="alinux rhel"\nID_LIKE=""', matches=False)
        self.check_release("ID=alinux\nNAME=Alinux\nNAME=", matches=True)
        self.check_release("NAME=other\nNAME=ALNX4", matches=True)

    def test_comments_lowercase_keys_and_metadata_are_ignored(self) -> None:
        self.check_release("", matches=False)
        self.check_release("ID\nALINUX=alinux\n", matches=False)
        self.check_release(
            "  # ID=alinux\nid=alnx\nId=Alinux4\nVERSION=alinux\n"
            "HOME_URL=https://example.org/alinux/\n",
            matches=False,
        )

    def test_caller_nocasematch_does_not_relax_key_matching(self) -> None:
        self.release.write_text("id=alinux\n", encoding="utf-8")
        result = self.run_matcher(
            "shopt -s nocasematch; "
            'if is_alinux_os_release "$2"; then exit 2; fi; shopt -q nocasematch'
        )
        self.assertEqual(result.stderr, "")
        self.assertEqual(result.returncode, 0, result.stderr)

    def stub_rpm_host(self) -> None:
        # The private PATH contains no installer, even if setup passes the OS check.
        (self.root / "dirname").symlink_to(shutil.which("dirname"))
        for tool, output in (("uname", "x86_64"), ("rpm", "1.0"), ("gcc", "gcc 12")):
            path = self.root / tool
            path.write_text(f"#!/bin/sh\necho '{output}'\n", encoding="utf-8")
            path.chmod(0o755)

    def test_check_env_warns_only_on_non_alinux(self) -> None:
        self.stub_rpm_host()
        (self.root / "Makefile").touch()
        self.env["OS_RELEASE_FILE"] = str(self.release)
        self.env["KERNEL_BUILD_DIR"] = str(self.root)
        cases = (("almalinux", "AlmaLinux 9", True), ("alnx4", "Cloud", False))
        for distro, name, warn in cases:
            with self.subTest(distro=distro):
                content = f'ID={distro}\nPRETTY_NAME="{name}"\n'
                self.release.write_text(content, encoding="utf-8")
                result = self.run_bash(str(SCRIPTS / "check-env.sh"))
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual("Not Alinux4 system" in result.stdout, warn)
                self.assertEqual(name in result.stdout, not warn)

    def test_setup_stops_at_eof_on_almalinux(self) -> None:
        self.stub_rpm_host()
        shutil.copy(PACKAGES, self.root)
        source = (SCRIPTS / "setup.sh").read_text(encoding="utf-8")
        setup = self.root / "setup.sh"
        setup.write_text(
            source.replace("/etc/os-release", self.release.name), encoding="utf-8"
        )
        for content in (
            "ID=almalinux\n",
            'ID=almalinux\nPRETTY_NAME="AlmaLinux (Alinux-compatible)"\n',
        ):
            with self.subTest(content=content):
                self.release.write_text(content, encoding="utf-8")
                result = self.run_bash(str(setup))
                self.assertEqual(result.returncode, 1)
                self.assertIn("Not Alinux4 system", result.stdout)
                self.assertIn("Aborted: non-interactive input or EOF.", result.stderr)
                self.assertNotIn("Step 3: Privilege Check", result.stdout)

    def test_verify_env_warns_on_almalinux(self) -> None:
        self.stub_rpm_host()
        self.env["OS_RELEASE_FILE"] = str(self.release)
        self.env["KERNEL_BUILD_DIR"] = str(self.root)
        cases = (("almalinux", "AlmaLinux 9", True), ("alnx4", "Cloud", False))
        for distro, name, warn in cases:
            with self.subTest(distro=distro):
                self.release.write_text(
                    f'ID={distro}\nPRETTY_NAME="{name}"\n', encoding="utf-8"
                )
                result = self.run_bash(str(SCRIPTS / "verify-env.sh"))
                self.assertEqual("Not Alinux4 system" in result.stdout, warn)
                self.assertEqual(f"OS: {name}" in result.stdout, not warn)

    def test_install_deps_warns_on_almalinux(self) -> None:
        self.stub_rpm_host()
        dnf = self.root / "dnf"
        dnf.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        dnf.chmod(0o755)
        build_dir = self.root / "lib" / "modules" / "x86_64" / "build"
        build_dir.mkdir(parents=True)
        (build_dir / "Makefile").touch()
        shutil.copy(PACKAGES, self.root)
        source = (SCRIPTS / "install-deps.sh").read_text(encoding="utf-8")
        source = source.replace('[ "$EUID" -ne 0 ]', "false")
        source = source.replace("/etc/os-release", self.release.name)
        source = source.replace(
            "/lib/modules/", str(self.root / "lib" / "modules") + "/"
        )
        script = self.root / "install-deps.sh"
        script.write_text(source, encoding="utf-8")
        cases = (("almalinux", "AlmaLinux 9", True), ("alnx4", "Cloud", False))
        for distro, name, warn in cases:
            with self.subTest(distro=distro):
                self.release.write_text(
                    f'ID={distro}\nPRETTY_NAME="{name}"\n', encoding="utf-8"
                )
                result = self.run_bash(str(script))
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual("Not an Alinux4 system" in result.stdout, warn)


if __name__ == "__main__":
    unittest.main()
