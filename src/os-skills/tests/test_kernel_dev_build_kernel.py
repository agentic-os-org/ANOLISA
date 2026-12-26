"""Regression tests for kernel-dev/scripts/build-kernel.sh."""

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
    / "build-kernel.sh"
)


def _write_exe(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


class TestBuildKernelScript(unittest.TestCase):
    def _prepare(self, root: Path, arch: str = "x86_64") -> tuple[Path, Path, Path]:
        fake_bin = root / "bin"
        fake_bin.mkdir()
        call_log = root / "calls.log"
        call_log.write_text("", encoding="utf-8")

        _write_exe(
            fake_bin / "uname",
            f"#!/bin/sh\ncase \"$1\" in\n-m) echo {arch} ;;\n-r) echo 6.6.0-fake ;;\nesac\n",
        )
        _write_exe(fake_bin / "nproc", "#!/bin/sh\necho 4\n")
        _write_exe(fake_bin / "sudo", '#!/bin/sh\nexec "$@"\n')
        _write_exe(
            fake_bin / "rpm",
            f'#!/bin/sh\necho "rpm $*" >> "{call_log}"\nexit 0\n',
        )
        _write_exe(
            fake_bin / "grub2-mkconfig",
            f'#!/bin/sh\necho "grub2 $*" >> "{call_log}"\nexit 0\n',
        )

        os_release = root / "os-release"
        os_release.write_text('ID="alinux"\n', encoding="utf-8")

        patched = root / "build-kernel.sh"
        text = (
            SCRIPT.read_text(encoding="utf-8")
            .replace("/etc/os-release", str(os_release))
            .replace('OUTPUT_DIR="/root/rpmbuild"', f'OUTPUT_DIR="{root}/rpmbuild"')
            .replace('WORK_DIR="/root/upstream-kernel"', f'WORK_DIR="{root}/upstream-kernel"')
            .replace('LOG_FILE="/root/kernel-build.log"', f'LOG_FILE="{root}/kernel-build.log"')
        )
        shutil.copy(SCRIPT.with_name("packages.sh"), root)
        for tool in ("bash", "dirname", "cut", "grep", "tr"):
            (fake_bin / tool).symlink_to(shutil.which(tool))
        _write_exe(patched, text)
        return patched, fake_bin, call_log

    def test_help_exits_zero_without_requiring_supported_arch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            patched, fake_bin, _ = self._prepare(root, arch="riscv64")
            env = os.environ.copy()
            env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
            proc = subprocess.run(
                ["bash", str(patched), "--help"],
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("Usage:", proc.stdout)

    def test_install_srpm_uses_detected_aarch64_rpm_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            patched, fake_bin, call_log = self._prepare(root, arch="aarch64")
            rpm_dir = root / "rpmbuild" / "RPMS" / "aarch64"
            rpm_dir.mkdir(parents=True)
            (rpm_dir / "kernel-6.6.0.aarch64.rpm").write_text("rpm", encoding="utf-8")

            env = os.environ.copy()
            env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
            proc = subprocess.run(
                ["bash", str(patched), "install", "srpm"],
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            logged = call_log.read_text(encoding="utf-8")
            self.assertIn(f"{rpm_dir}/kernel-6.6.0.aarch64.rpm", logged)

    def test_install_upstream_rejects_traversal_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            patched, fake_bin, _ = self._prepare(root, arch="x86_64")
            env = os.environ.copy()
            env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
            proc = subprocess.run(
                ["bash", str(patched), "install", "upstream", "../evil"],
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("Invalid kernel version", proc.stdout + proc.stderr)

    def test_install_deps_fails_when_yum_install_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            patched, fake_bin, _ = self._prepare(root, arch="x86_64")
            _write_exe(fake_bin / "yum", "#!/bin/sh\nexit 1\n")
            env = os.environ.copy()
            env["PATH"] = str(fake_bin)
            proc = subprocess.run(
                [
                    "bash",
                    "-c",
                    f'set -eo pipefail; source "{patched}"; SUDO_CMD=""; install_deps',
                ],
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                env=env,
            )
            self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("Failed to install required build dependencies", proc.stdout + proc.stderr)
            self.assertNotIn("Dependencies installed", proc.stdout)

    def test_install_deps_succeeds_when_yum_install_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            patched, fake_bin, _ = self._prepare(root, arch="x86_64")
            _write_exe(fake_bin / "yum", "#!/bin/sh\nexit 0\n")
            env = os.environ.copy()
            env["PATH"] = str(fake_bin)
            proc = subprocess.run(
                [
                    "bash",
                    "-c",
                    f'set -eo pipefail; source "{patched}"; SUDO_CMD=""; install_deps',
                ],
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                env=env,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("Dependencies installed", proc.stdout)

    def test_install_srpm_rejects_symlink_and_non_regular_log_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            patched, fake_bin, call_log = self._prepare(root, arch="x86_64")
            rpm_dir = root / "rpmbuild" / "RPMS" / "x86_64"
            rpm_dir.mkdir(parents=True)
            (rpm_dir / "kernel-6.6.0.x86_64.rpm").write_text("rpm", encoding="utf-8")
            sentinel = root / "sentinel.txt"
            sentinel.write_text("untouched", encoding="utf-8")
            log_path = root / "kernel-build.log"
            env = os.environ.copy()
            env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"

            log_path.symlink_to(sentinel)
            proc = subprocess.run(
                ["bash", str(patched), "install", "srpm"],
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("Refusing unsafe log file", proc.stdout + proc.stderr)
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "untouched")
            self.assertEqual(call_log.read_text(encoding="utf-8"), "")

            log_path.unlink()
            log_path.mkdir()
            proc = subprocess.run(
                ["bash", str(patched), "install", "srpm"],
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("Refusing unsafe log file", proc.stdout + proc.stderr)
            self.assertEqual(call_log.read_text(encoding="utf-8"), "")

    def test_status_uses_os_release_file_override_and_falls_back_to_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            patched, fake_bin, _ = self._prepare(root, arch="x86_64")
            env = {**os.environ, "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}", "OS_RELEASE_FILE": str(root / "missing-os-release")}
            proc = subprocess.run(["bash", str(patched), "status"], capture_output=True, text=True, env=env)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("System detected: x86_64 (unknown)", proc.stdout)

    def test_upstream_rejects_zero_parallel_jobs_before_installing_dependencies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            patched, fake_bin, call_log = self._prepare(root, arch="x86_64")
            _write_exe(fake_bin / "yum", f'#!/bin/sh\necho "yum $*" >> "{call_log}"\nexit 0\n')
            env = {**os.environ, "PATH": str(fake_bin)}
            proc = subprocess.run(["bash", str(patched), "upstream", "6.12.9", "0"], capture_output=True, text=True, env=env)
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("Invalid parallel jobs", proc.stdout + proc.stderr)
            self.assertEqual(call_log.read_text(encoding="utf-8"), "")

    def test_invalid_kernel_version_stops_before_installing_dependencies(self) -> None:
        for method, bad_version in (
            ("srpm", "../evil"),
            ("srpm", "6.6.102/../../evil"),
            ("srpm", ".x86_64"),
            ("srpm", "-bad"),
            ("srpm", "6.6.102*"),
            ("upstream", "../evil"),
        ):
            with self.subTest(method=method, version=bad_version), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                patched, fake_bin, call_log = self._prepare(root, arch="x86_64")
                _write_exe(
                    fake_bin / "yum",
                    f'#!/bin/sh\necho "yum $*" >> "{call_log}"\nexit 0\n',
                )
                env = {**os.environ, "PATH": str(fake_bin)}
                proc = subprocess.run(
                    ["bash", str(patched), method, bad_version, "2"],
                    capture_output=True,
                    text=True,
                    env=env,
                )
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn("Invalid kernel version", proc.stdout + proc.stderr)
                self.assertEqual(call_log.read_text(encoding="utf-8"), "")

    def test_status_reads_srpm_log_from_configured_log_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            patched, fake_bin, _ = self._prepare(root, arch="x86_64")
            log_path = root / "kernel-build.log"
            log_path.write_text("srpm build line 1\nsrpm build complete\n", encoding="utf-8")
            env = {**os.environ, "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}"}
            proc = subprocess.run(["bash", str(patched), "status"], capture_output=True, text=True, env=env)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            srpm_section = proc.stdout.split("Upstream Build Log:")[0]
            self.assertIn("srpm build complete", srpm_section)
            self.assertNotIn("SRPM build log not found", srpm_section)

    def test_upstream_build_clears_caller_make_environment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            patched, fake_bin, _ = self._prepare(root, arch="x86_64")
            for manager in ("yum", "dnf", "apt-get"):
                _write_exe(fake_bin / manager, "#!/bin/sh\nexit 0\n")
            make_env_log = root / "make-env.log"
            _write_exe(
                fake_bin / "make",
                "#!/bin/sh\n"
                f'env | grep -E "^(MAKEFLAGS|GNUMAKEFLAGS|MFLAGS|MAKEFILES|MAKEOVERRIDES|MAKELEVEL|MAKE)=" >> "{make_env_log}" || true\n'
                "exit 0\n",
            )
            work = root / "upstream-kernel"
            source = work / "linux-6.12.9"
            source.mkdir(parents=True)
            (source / "Makefile").write_text("all:\n\t@true\n", encoding="utf-8")
            (work / "linux-6.12.9.tar.xz").write_bytes(b"tarball")
            env = os.environ.copy()
            env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
            env.update(
                {
                    "MAKEFLAGS": "-n", "GNUMAKEFLAGS": "-t", "MFLAGS": "-q",
                    "MAKEFILES": "/nonexistent.mk", "MAKEOVERRIDES": "CC=false",
                    "MAKELEVEL": "3", "MAKE": "/nonexistent/make",
                }
            )
            proc = subprocess.run(
                ["bash", str(patched), "upstream", "6.12.9", "4", "defconfig"],
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("Upstream build completed", proc.stdout)
            self.assertEqual(make_env_log.read_text(encoding="utf-8"), "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
