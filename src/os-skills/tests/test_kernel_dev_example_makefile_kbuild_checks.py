# SPDX-License-Identifier: Apache-2.0
"""Regression tests for kernel-dev example Kbuild directory checks."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

EXAMPLES_DIR = Path(__file__).resolve().parents[1] / "devops/kernel-dev/examples"
MODULES = ("char_device", "hello_module", "param_module", "proc_module")


@unittest.skipUnless(os.name == "posix", "POSIX shell is required")
class KernelDevExampleKbuildChecksTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.make = shutil.which("make")
        if cls.make is None:
            raise unittest.SkipTest("make is not available")

    def _run(
        self,
        module: str,
        target: str,
        kdir: Path,
        *,
        env_extra: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "LC_ALL": "C",
        }
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            [
                self.make,
                "-s",
                "-f",
                str(EXAMPLES_DIR / module / "Makefile"),
                f"KERNEL_DIR={kdir}",
                target,
            ],
            cwd=str(kdir.parent),
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )

    def test_missing_directory_hint_mentions_debian_headers(self) -> None:
        for module in MODULES:
            with self.subTest(module=module), tempfile.TemporaryDirectory() as tmp:
                kdir = Path(tmp) / "missing-kdir"
                result = self._run(module, "all", kdir)
                output = result.stdout + result.stderr
                self.assertNotEqual(result.returncode, 0, output)
                self.assertIn("sudo yum install kernel-devel", output)
                self.assertIn("sudo apt-get install linux-headers", output)

    def test_check_deps_rejects_directory_without_makefile(self) -> None:
        for module in MODULES:
            with self.subTest(module=module), tempfile.TemporaryDirectory() as tmp:
                kdir = Path(tmp) / "empty-kdir"
                kdir.mkdir()
                result = self._run(module, "all", kdir)
                output = result.stdout + result.stderr
                self.assertNotEqual(result.returncode, 0, output)
                self.assertIn("Kernel build Makefile not found or not readable", output)
                self.assertNotIn("Kernel build directory:", output)

    def test_check_deps_rejects_unreadable_makefile(self) -> None:
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            self.skipTest("root can read mode-000 files")
        for module in MODULES:
            with self.subTest(module=module), tempfile.TemporaryDirectory() as tmp:
                kdir = Path(tmp) / "unreadable-kdir"
                kdir.mkdir()
                makefile = kdir / "Makefile"
                makefile.write_text("all:\n\t@true\n", encoding="utf-8")
                makefile.chmod(0)
                try:
                    result = self._run(module, "check-deps", kdir)
                finally:
                    makefile.chmod(0o644)
                output = result.stdout + result.stderr
                self.assertNotEqual(result.returncode, 0, output)
                self.assertIn("Kernel build Makefile not found or not readable", output)

    def test_check_deps_rejects_inaccessible_directory(self) -> None:
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            self.skipTest("root can access mode-000 directories")
        for module in MODULES:
            with self.subTest(module=module), tempfile.TemporaryDirectory() as tmp:
                kdir = Path(tmp) / "inaccessible-kdir"
                kdir.mkdir()
                (kdir / "Makefile").write_text("all:\n\t@true\n", encoding="utf-8")
                kdir.chmod(0)
                try:
                    result = self._run(module, "check-deps", kdir)
                finally:
                    kdir.chmod(0o755)
                output = result.stdout + result.stderr
                self.assertNotEqual(result.returncode, 0, output)
                self.assertIn("Kernel build directory is not accessible", output)

    def test_clean_skips_inaccessible_directory(self) -> None:
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            self.skipTest("root can access mode-000 directories")
        for module in MODULES:
            with self.subTest(module=module), tempfile.TemporaryDirectory() as tmp:
                kdir = Path(tmp) / "inaccessible-kdir"
                kdir.mkdir()
                (kdir / "Makefile").write_text("clean:\n\t@echo kbuild-clean\n", encoding="utf-8")
                kdir.chmod(0)
                try:
                    result = self._run(module, "clean", kdir)
                finally:
                    kdir.chmod(0o755)
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, 0, output)
                self.assertIn("Kernel build directory is not accessible", output)
                self.assertIn("skipping clean", output)

    def test_check_deps_accepts_valid_makefile(self) -> None:
        for module in MODULES:
            with self.subTest(module=module), tempfile.TemporaryDirectory() as tmp:
                kdir = Path(tmp) / "valid-kdir"
                kdir.mkdir()
                (kdir / "Makefile").write_text("all:\n\t@true\n", encoding="utf-8")
                result = self._run(module, "check-deps", kdir)
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, 0, output)
                self.assertIn(f"Kernel build directory: {kdir}", output)

    def test_clean_skips_directory_without_makefile(self) -> None:
        for module in MODULES:
            with self.subTest(module=module), tempfile.TemporaryDirectory() as tmp:
                kdir = Path(tmp) / "empty-kdir"
                kdir.mkdir()
                result = self._run(module, "clean", kdir)
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, 0, output)
                self.assertIn("Kernel build Makefile not found or not readable", output)
                self.assertIn("skipping clean", output)

    def test_clean_skips_unreadable_makefile(self) -> None:
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            self.skipTest("root can read mode-000 files")
        for module in MODULES:
            with self.subTest(module=module), tempfile.TemporaryDirectory() as tmp:
                kdir = Path(tmp) / "unreadable-kdir"
                kdir.mkdir()
                makefile = kdir / "Makefile"
                makefile.write_text("clean:\n\t@echo kbuild-clean\n", encoding="utf-8")
                makefile.chmod(0)
                try:
                    result = self._run(module, "clean", kdir)
                finally:
                    makefile.chmod(0o644)
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, 0, output)
                self.assertIn("Kernel build Makefile not found or not readable", output)
                self.assertIn("skipping clean", output)

    def test_modules_target_accepts_valid_makefile(self) -> None:
        for module in MODULES:
            with self.subTest(module=module), tempfile.TemporaryDirectory() as tmp:
                kdir = Path(tmp) / "valid-kdir"
                kdir.mkdir()
                (kdir / "Makefile").write_text(
                    "modules:\n\t@echo kbuild-modules\n", encoding="utf-8"
                )
                result = self._run(module, "modules", kdir)
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, 0, output)
                self.assertNotIn("Kernel build directory:", output)
                self.assertIn("kbuild-modules", output)

    def test_clean_skips_missing_directory(self) -> None:
        for module in MODULES:
            with self.subTest(module=module), tempfile.TemporaryDirectory() as tmp:
                kdir = Path(tmp) / "missing-kdir"
                result = self._run(module, "clean", kdir)
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, 0, output)
                self.assertIn("Kernel build directory not found", output)
                self.assertIn("skipping clean", output)

    def test_clean_invokes_kbuild_when_makefile_exists(self) -> None:
        for module in MODULES:
            with self.subTest(module=module), tempfile.TemporaryDirectory() as tmp:
                kdir = Path(tmp) / "valid-kdir"
                kdir.mkdir()
                (kdir / "Makefile").write_text(
                    "clean:\n\t@echo kbuild-clean\n", encoding="utf-8"
                )
                result = self._run(module, "clean", kdir)
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, 0, output)
                self.assertIn("kbuild-clean", output)


if __name__ == "__main__":
    unittest.main()
