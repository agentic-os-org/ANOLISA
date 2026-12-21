"""Regression tests for check-env.sh kernel build directory validation."""

import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "devops"
    / "kernel-dev"
    / "scripts"
    / "check-env.sh"
)

KERNEL_VER = "9.9.9-fake"


def _write_exe(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


class TestCheckEnvBuildDir(unittest.TestCase):
    def _run_check_env(self, setup_build_entry) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_bin = root / "bin"
            fake_bin.mkdir()

            _write_exe(
                fake_bin / "uname",
                f"#!/bin/sh\ncase \"$1\" in\n-m) echo x86_64 ;;\n-r) echo {KERNEL_VER} ;;\nesac\n",
            )
            _write_exe(fake_bin / "rpm", "#!/bin/sh\necho 1.0.0\nexit 0\n")
            _write_exe(fake_bin / "gcc", "#!/bin/sh\necho 'gcc (fake) 12.0'\n")

            mod_dir = root / "lib" / "modules" / KERNEL_VER
            mod_dir.mkdir(parents=True)
            build_path = mod_dir / "build"
            setup_build_entry(root, build_path)

            patched_script = root / "check-env.sh"
            text = SCRIPT.read_text(encoding="utf-8").replace(
                'BUILD_DIR="/lib/modules/$KERNEL_VER/build"',
                f'BUILD_DIR="{root}/lib/modules/$KERNEL_VER/build"',
            )
            _write_exe(patched_script, text)

            env = os.environ.copy()
            shutil.copy(SCRIPT.with_name("packages.sh"), root)
            for tool in ("bash", "dirname", "grep", "cut", "head", "readlink"):
                (fake_bin / tool).symlink_to(shutil.which(tool))
            env["PATH"] = str(fake_bin)
            return subprocess.run(
                ["bash", str(patched_script)],
                capture_output=True,
                text=True,
                env=env,
            )

    def test_valid_directory_succeeds(self) -> None:
        def setup(_root: Path, build: Path) -> None:
            build.mkdir()
            (build / "Makefile").write_text("all:\n", encoding="utf-8")

        proc = self._run_check_env(setup)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("All dependencies are installed!", proc.stdout)

    def test_valid_symlink_to_directory_succeeds(self) -> None:
        def setup(root: Path, build: Path) -> None:
            target = root / "kernel-src"
            target.mkdir()
            (target / "Makefile").write_text("all:\n", encoding="utf-8")
            build.symlink_to(target)

        proc = self._run_check_env(setup)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("All dependencies are installed!", proc.stdout)

    def test_directory_without_makefile_fails_as_incomplete(self) -> None:
        proc = self._run_check_env(lambda _root, build: build.mkdir())
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("missing Makefile", proc.stdout)
        self.assertIn(f"sudo yum install -y kernel-devel-{KERNEL_VER}", proc.stdout)

    def test_dangling_symlink_fails_and_suggests_kernel_devel(self) -> None:
        proc = self._run_check_env(
            lambda root, build: build.symlink_to(root / "missing-kernel-src")
        )
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn(f"sudo yum install -y kernel-devel-{KERNEL_VER}", proc.stdout)

    def test_symlink_to_file_fails_and_suggests_kernel_devel(self) -> None:
        def setup(root: Path, build: Path) -> None:
            target = root / "not-a-dir"
            target.write_text("file\n", encoding="utf-8")
            build.symlink_to(target)

        proc = self._run_check_env(setup)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn(f"sudo yum install -y kernel-devel-{KERNEL_VER}", proc.stdout)

    def test_regular_file_fails_and_suggests_kernel_devel(self) -> None:
        proc = self._run_check_env(lambda _root, build: build.write_text("x", encoding="utf-8"))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn(f"sudo yum install -y kernel-devel-{KERNEL_VER}", proc.stdout)

    def test_missing_build_dir_fails_with_not_found(self) -> None:
        proc = self._run_check_env(lambda _root, _build: None)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("(not found)", proc.stdout)
        self.assertIn(f"sudo yum install -y kernel-devel-{KERNEL_VER}", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
