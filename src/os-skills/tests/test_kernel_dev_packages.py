# SPDX-License-Identifier: Apache-2.0
"""Exercise kernel-dev package operations without access to host package managers."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "devops/kernel-dev/scripts"
KERNEL = "6.8.0-51-generic"
INSTALLERS = ("install-deps.sh", "build-kernel.sh")
DEB_TOOLS = {
    "gcc",
    "g++",
    "make",
    "binutils",
    "flex",
    "bison",
    "libelf-dev",
    "libssl-dev",
    "libncurses-dev",
    "bc",
    "dwarves",
    "perl",
    "python3",
    "kmod",
}
DEB_COMMON = DEB_TOOLS | {"python3-dev", "git", "ccache", "wget", "curl"}
MANAGER = """echo "${0##*/} ${DEBIAN_FRONTEND:-default} $*" >> calls
[ "$1" != "$FAIL" ] || exit 42
"""


@unittest.skipUnless(shutil.which("bash"), "requires bash")
class KernelPackages(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        for tool in ("dirname", "head", "grep", "readlink", "env", "cut", "tr"):
            (self.bin / tool).symlink_to(shutil.which(tool))
        self.stub("uname", f'[ "$1" = -m ] && echo x86_64 || echo {KERNEL}')
        self.stub("gcc", "echo 'gcc (test) 13'")
        self.stub("dpkg", '[ "$1" = --print-architecture ] && echo amd64')
        self.stub("sudo", 'exec "$@"')
        build = self.root / "modules" / KERNEL / "build"
        build.mkdir(parents=True)
        (build / "Makefile").touch()
        for name in ("check-env.sh", "packages.sh", *INSTALLERS):
            script = SCRIPTS / name
            source = script.read_text(encoding="utf-8")
            source = source.replace("/lib/modules/", str(self.root / "modules") + "/")
            source = source.replace("/etc/os-release", str(self.root / "os-release"))
            if script.name == "install-deps.sh":
                source = source.replace('[ "$EUID" -ne 0 ]', "false")
            (self.root / script.name).write_text(source, encoding="utf-8")

    def stub(self, name: str, body: str) -> None:
        path = self.bin / name
        path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
        path.chmod(0o755)

    def run_script(
        self, script: str, fail: str = "", method: str = "upstream"
    ) -> subprocess.CompletedProcess[str]:
        (self.root / "calls").write_text("", encoding="utf-8")
        args = [str(self.root / script)]
        if script == "build-kernel.sh":
            args = [
                "-c",
                (
                    'script=$1; shift; source "$script"; '
                    "build_upstream() { echo BUILD; }; "
                    'build_srpm() { echo BUILD; }; main "$@"'
                ),
                "bash",
                *args,
                method,
                "6.8.1",
                "2",
            ]
        return subprocess.run(
            [shutil.which("bash"), *args],
            cwd=self.root,
            env={"PATH": str(self.bin), "FAIL": fail, "LC_ALL": "C"},
            capture_output=True,
            check=False,
            text=True,
            timeout=10,
        )

    def calls(self) -> list[str]:
        return (self.root / "calls").read_text(encoding="utf-8").splitlines()

    def test_debian_status_and_remediation(self) -> None:
        self.stub("rpm", "exit 1")
        self.stub("apt-get", MANAGER)
        self.stub(
            "dpkg-query",
            r"""
[ "$1" = -W ] && [ "$2" = '-f=${Architecture} ${db:Status-Eflag} ${db:Status-Status}\n' ] || exit 2
echo "$3" >> calls
case "$FAIL:$3" in
    missing:make) echo "amd64 ok config-files" ;;
    missing:flex) echo "amd64 ok half-configured" ;;
    missing:bison) echo "amd64 reinstreq installed" ;;
    missing:libelf-dev) echo "amd64 ok installed"; exit 1 ;;
    missing:linux-headers-*) exit 1 ;;
    *) echo "amd64 ok installed" ;;
esac""",
        )
        proc = self.run_script("check-env.sh")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(set(self.calls()), DEB_COMMON | {f"linux-headers-{KERNEL}"})
        self.assertNotIn("(missing)", proc.stdout)
        proc = self.run_script("check-env.sh", fail="missing")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("make (missing)", proc.stdout)
        self.assertNotIn("gcc (missing)", proc.stdout)
        self.assertIn(
            f"sudo apt-get install -y make flex bison libelf-dev linux-headers-{KERNEL}",
            proc.stdout,
        )
        self.assertNotIn("yum", proc.stdout)

    def _dpkg_status_file(self) -> Path:
        admindir = self.root / "dpkg-admin"
        # dpkg-query 1.19 scans updates/ even for a read-only query.
        (admindir / "updates").mkdir(parents=True)
        self.stub(
            "dpkg-query",
            f'exec "{shutil.which("dpkg-query")}" --admindir="{admindir}" "$@"',
        )
        return admindir / "status"

    @unittest.skipUnless(shutil.which("dpkg-query"), "requires dpkg-query")
    def test_held_kernel_headers_are_installed(self) -> None:
        with self._dpkg_status_file().open("w", encoding="utf-8") as status:
            for package in sorted(DEB_COMMON | {f"linux-headers-{KERNEL}"}):
                selection = "install" if package in DEB_COMMON else "hold"
                status.write(
                    f"Package: {package}\nStatus: {selection} ok installed\n"
                    "Architecture: all\nVersion: 1\nMaintainer: Test <test@example.org>\n"
                    "Description: test dependency\n\n"
                )
        proc = self.run_script("check-env.sh")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("(missing)", proc.stdout)

    @unittest.skipUnless(shutil.which("dpkg-query"), "requires dpkg-query")
    def test_debian_package_checks_use_native_or_all_architecture(self) -> None:
        entries = {
            "libelf-dev": [("amd64", "install ok installed"), ("i386", "install ok installed")],
            "libssl-dev": [("i386", "install ok installed")],
            "libncurses-dev": [("amd64", "deinstall ok config-files"),
                               ("i386", "install ok installed")],
        }
        with self._dpkg_status_file().open("w", encoding="utf-8") as status:
            for package in sorted(DEB_COMMON | {f"linux-headers-{KERNEL}"}):
                for arch, state in entries.get(package, [("all", "install ok installed")]):
                    multiarch = "Multi-Arch: same\n" if arch != "all" else ""
                    status.write(
                        f"Package: {package}\nStatus: {state}\n"
                        f"Architecture: {arch}\n{multiarch}"
                        "Version: 1\nMaintainer: Test <test@example.org>\n"
                        "Description: test dependency\n\n"
                    )

        proc = self.run_script("check-env.sh")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("sudo apt-get install -y libssl-dev libncurses-dev", proc.stdout)
        self.assertNotIn("libelf-dev (missing)", proc.stdout)
        self.assertNotIn("gcc (missing)", proc.stdout)

    def test_missing_query_tool(self) -> None:
        proc = self.run_script("check-env.sh")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("dpkg-query", proc.stderr)
        self.assertIn("rpm", proc.stderr)
        self.assertNotIn("(missing)", proc.stdout)

    def test_rpm_check_rejects_empty_and_failed_version_queries(self) -> None:
        self.stub("dnf", MANAGER)
        self.stub(
            "rpm",
            """
case "$2" in
    gcc) exit 0 ;;
    make) echo 1.0; exit 1 ;;
    *) echo 1.0 ;;
esac""",
        )
        proc = self.run_script("check-env.sh")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("sudo dnf install -y gcc make", proc.stdout)
        self.assertIn(f"kernel-devel-{KERNEL} (1.0)", proc.stdout)

    def test_debian_missing_build_directory(self) -> None:
        self.stub("dpkg-query", "echo 'all ok installed'")
        (self.root / "modules" / KERNEL / "build" / "Makefile").unlink()
        proc = self.run_script("check-env.sh")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("missing Makefile", proc.stdout)
        self.assertIn(f"sudo apt-get install -y linux-headers-{KERNEL}", proc.stdout)
        self.assertNotIn("kernel-build-dir", proc.stdout)

    @staticmethod
    def _install_lines(output: str) -> list[str]:
        return [
            line.strip()
            for line in output.splitlines()
            if line.strip().startswith("sudo ")
        ]

    def test_debian_missing_headers_and_build_dir_lists_package_once(self) -> None:
        self.stub(
            "dpkg-query",
            'case "$3" in linux-headers-*) exit 1 ;; esac; echo "all ok installed"',
        )
        shutil.rmtree(self.root / "modules" / KERNEL / "build")
        proc = self.run_script("check-env.sh")
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, output)
        self.assertEqual(
            self._install_lines(proc.stdout),
            [f"sudo apt-get install -y linux-headers-{KERNEL}"],
            output,
        )
        self.assertIn("the build directory", proc.stdout)

    def test_debian_installed_headers_with_missing_build_dir_suggests_package_once(self) -> None:
        self.stub("dpkg-query", "echo 'all ok installed'")
        shutil.rmtree(self.root / "modules" / KERNEL / "build")
        proc = self.run_script("check-env.sh")
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, output)
        self.assertEqual(
            self._install_lines(proc.stdout),
            [f"sudo apt-get install -y linux-headers-{KERNEL}"],
            output,
        )

    def test_debian_missing_other_package_and_build_dir_keep_separate_commands(self) -> None:
        self.stub(
            "dpkg-query",
            'case "$3" in gcc) exit 1 ;; esac; echo "all ok installed"',
        )
        shutil.rmtree(self.root / "modules" / KERNEL / "build")
        proc = self.run_script("check-env.sh")
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, output)
        self.assertEqual(
            self._install_lines(proc.stdout),
            [
                "sudo apt-get install -y gcc",
                f"sudo apt-get install -y linux-headers-{KERNEL}",
            ],
            output,
        )

    def test_debian_healthy_host_has_no_install_hint(self) -> None:
        self.stub("dpkg-query", "echo 'all ok installed'")
        proc = self.run_script("check-env.sh")
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, output)
        self.assertIn("All dependencies are installed!", proc.stdout)
        self.assertEqual(self._install_lines(proc.stdout), [], output)

    def test_debian_check_env_accepts_only_dwarves_installed(self) -> None:
        self.stub("apt-get", MANAGER)
        self.stub(
            "dpkg-query",
            r"""
echo "$3" >> calls
case "$3" in
    pahole) exit 1 ;;
    *) echo "amd64 ok installed" ;;
esac""",
        )
        proc = self.run_script("check-env.sh")
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, output)
        self.assertIn("All dependencies are installed!", proc.stdout)
        self.assertNotIn("pahole", self.calls())
        self.assertEqual(self.calls().count("dwarves"), 1)

    def test_debian_check_env_accepts_only_pahole_installed(self) -> None:
        self.stub("apt-get", MANAGER)
        for dwarves_case in (
            "dwarves) exit 1 ;;",
            'dwarves) echo "amd64 ok config-files" ;;',
        ):
            with self.subTest(dwarves_case=dwarves_case):
                self.stub(
                    "dpkg-query",
                    f"""
echo "$3" >> calls
case "$3" in
    {dwarves_case}
    pahole) echo "amd64 ok installed" ;;
    *) echo "amd64 ok installed" ;;
esac""",
                )
                proc = self.run_script("check-env.sh")
                output = proc.stdout + proc.stderr
                self.assertEqual(proc.returncode, 0, output)
                self.assertIn("All dependencies are installed!", proc.stdout)
                self.assertNotIn("dwarves (missing)", proc.stdout)
                self.assertIn("pahole", self.calls())

    def test_debian_check_env_missing_dwarves_and_pahole_suggests_dwarves_once(self) -> None:
        self.stub("apt-get", MANAGER)
        cases = (
            ("neither_installed", "dwarves|pahole) exit 1 ;;"),
            (
                "foreign_arch_pahole",
                'dwarves) exit 1 ;;\n    pahole) echo "i386 ok installed" ;;',
            ),
            (
                "incomplete_pahole",
                'dwarves) exit 1 ;;\n    pahole) echo "amd64 ok config-files" ;;',
            ),
            (
                "broken_pahole",
                'dwarves) exit 1 ;;\n    pahole) echo "amd64 reinstreq installed" ;;',
            ),
        )
        for label, case_branch in cases:
            with self.subTest(case=label):
                self.stub(
                    "dpkg-query",
                    f"""
case "$3" in
    {case_branch}
    *) echo "amd64 ok installed" ;;
esac""",
                )
                proc = self.run_script("check-env.sh")
                output = proc.stdout + proc.stderr
                self.assertEqual(proc.returncode, 1, output)
                self.assertIn("dwarves (missing)", proc.stdout)
                self.assertEqual(proc.stdout.count("dwarves (missing)"), 1, output)
                self.assertNotIn("pahole", proc.stdout)
                self.assertEqual(
                    self._install_lines(proc.stdout),
                    ["sudo apt-get install -y dwarves"],
                    output,
                )

    def test_debian_install(self) -> None:
        for tool in ("apt-get", "dnf", "yum"):
            self.stub(tool, MANAGER)
        self.stub("dpkg-query", "exit 0")
        for script in INSTALLERS:
            with self.subTest(script=script):
                proc = self.run_script(script)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                update, install, *rest = self.calls()
                self.assertEqual(update, "apt-get default update")
                self.assertTrue(
                    install.startswith("apt-get noninteractive install -y ")
                )
                tokens = install.split()[4:]
                self.assertEqual(set(tokens), DEB_COMMON)
                self.assertEqual(tokens.count("dwarves"), 1)
                self.assertNotIn("pahole", tokens)
                if script == "install-deps.sh":
                    self.assertEqual(
                        rest,
                        [f"apt-get noninteractive install -y linux-headers-{KERNEL}"],
                    )
                else:
                    self.assertEqual(rest, [])
                    self.assertIn("Dependencies installed", proc.stdout)
                    self.assertIn("BUILD", proc.stdout)

    def test_rpm_install(self) -> None:
        self.stub("rpm", "exit 0")
        for manager in ("yum", "dnf"):
            self.stub(manager, MANAGER)
            for script in INSTALLERS:
                with self.subTest(manager=manager, script=script):
                    proc = self.run_script(script)
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    install, *rest = self.calls()
                    self.assertTrue(
                        install.startswith(f"{manager} default install -y ")
                    )
                    self.assertIn("gcc-c++", install)
                    tokens = install.split()
                    self.assertIn("elfutils-libelf-devel", tokens)
                    self.assertIn("dwarves", tokens)
                    self.assertNotIn("libelf-devel", tokens)
                    self.assertNotIn("pahole", tokens)
                    self.assertNotIn("ccache", tokens)
                    if script == "install-deps.sh":
                        self.assertEqual(
                            rest,
                            [
                                (
                                    f"{manager} default install -y kernel-devel-{KERNEL} "
                                    f"kernel-headers-{KERNEL}"
                                )
                            ],
                        )
                    else:
                        self.assertIn("rpm-build", install)

    def test_missing_manager_and_failed_operations_stop_both_scripts(self) -> None:
        for manager, fail, expected_calls in (
            ("", "", 0),
            ("yum", "install", 1),
            ("dnf", "install", 1),
            ("apt-get", "update", 1),
            ("apt-get", "install", 2),
        ):
            if manager:
                self.stub(manager, MANAGER)
            for script in INSTALLERS:
                with self.subTest(script=script, manager=manager, fail=fail):
                    proc = self.run_script(script, fail=fail)
                    self.assertNotEqual(proc.returncode, 0)
                    output = proc.stdout + proc.stderr
                    self.assertRegex(output, "(?i)error|failed")
                    self.assertNotIn("Dependencies installed", output)
                    self.assertNotIn("Installation Complete!", output)
                    self.assertNotIn("BUILD", output)
                    self.assertEqual(len(self.calls()), expected_calls)
            if manager:
                (self.bin / manager).unlink()

    def test_header_install_failure_propagates(self) -> None:
        self.stub("apt-get", MANAGER + 'case "$3" in linux-headers-*) exit 23 ;; esac')
        proc = self.run_script("install-deps.sh")
        self.assertEqual(proc.returncode, 23)
        self.assertIn("failed to install kernel development packages", proc.stderr)
        self.assertNotIn("Installation Complete!", proc.stdout)

    def test_srpm_requires_rpm_tools_before_install(self) -> None:
        self.stub("apt-get", MANAGER)
        proc = self.run_script("build-kernel.sh", method="srpm")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("SRPM", proc.stdout + proc.stderr)
        self.assertEqual(self.calls(), [])
