# SPDX-License-Identifier: Apache-2.0
"""Check the kernel-dev package names selected for each package manager."""

from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path

PACKAGES = (
    Path(__file__).resolve().parents[1]
    / "devops"
    / "kernel-dev"
    / "scripts"
    / "packages.sh"
)
BASH = shutil.which("bash")
KERNEL = "6.6.102-5.3.1.alnx4.x86_64"


@unittest.skipUnless(BASH, "requires bash")
class KernelDevPackageNameTests(unittest.TestCase):
    def package_lists(self, manager: str) -> dict[str, list[str]]:
        script = (
            'source "$1"; '
            'PKG_MGR="$2"; KERNEL_VER="$3"; set_package_lists; '
            'printf "PACKAGES\\n"; printf "%s\\n" "${PACKAGES[@]}"; '
            'printf "KERNEL_PACKAGES\\n"; printf "%s\\n" "${KERNEL_PACKAGES[@]}"; '
            'printf "COMMON_PACKAGES\\n"; printf "%s\\n" "${COMMON_PACKAGES[@]}"'
        )
        result = subprocess.run(
            [BASH, "--noprofile", "--norc", "-c", script, "bash", str(PACKAGES), manager, KERNEL],
            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        lists: dict[str, list[str]] = {}
        current = ""
        for line in result.stdout.splitlines():
            if line in ("PACKAGES", "KERNEL_PACKAGES", "COMMON_PACKAGES"):
                current = line
                lists[current] = []
            else:
                lists[current].append(line)
        return lists

    def test_rpm_packages_are_available_on_alinux4(self) -> None:
        lists = self.package_lists("dnf")
        packages = lists["PACKAGES"]
        common = lists["COMMON_PACKAGES"]
        self.assertIn("elfutils-libelf-devel", packages)
        self.assertNotIn("libelf-devel", packages)
        self.assertNotIn("ccache", common)
        self.assertIn("bc", packages)
        self.assertIn("bc", common)
        self.assertEqual(packages.count("bc"), 1)
        self.assertEqual(common.count("bc"), 1)
        self.assertEqual(len(common), len(set(common)))
        self.assertIn("dwarves", packages)
        self.assertNotIn("pahole", packages)

    def test_rpm_kernel_packages_use_running_release(self) -> None:
        lists = self.package_lists("yum")
        self.assertEqual(
            lists["KERNEL_PACKAGES"],
            [f"kernel-devel-{KERNEL}", f"kernel-headers-{KERNEL}"],
        )

    def test_apt_packages_keep_debian_names_and_ccache(self) -> None:
        lists = self.package_lists("apt-get")
        packages = lists["PACKAGES"]
        common = lists["COMMON_PACKAGES"]
        self.assertIn("libelf-dev", packages)
        self.assertNotIn("elfutils-libelf-devel", packages)
        self.assertIn("dwarves", packages)
        self.assertNotIn("pahole", packages)
        self.assertNotIn("pahole", common)
        self.assertEqual(packages.count("dwarves"), 1)
        self.assertEqual(common.count("dwarves"), 1)
        self.assertEqual(len(common), len(set(common)))
        self.assertIn("ccache", common)
        self.assertIn("python3-dev", common)
        self.assertEqual(lists["KERNEL_PACKAGES"], [f"linux-headers-{KERNEL}"])

    def test_apt_and_rpm_common_lists_include_shared_tools(self) -> None:
        for manager in ("apt-get", "dnf", "yum"):
            with self.subTest(manager=manager):
                common = self.package_lists(manager)["COMMON_PACKAGES"]
                for tool in ("bc", "git", "dwarves", "wget", "curl"):
                    self.assertIn(tool, common)


if __name__ == "__main__":
    unittest.main()
