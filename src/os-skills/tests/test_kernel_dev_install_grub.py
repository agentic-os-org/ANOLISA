#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""CLI regression tests for cross-distro GRUB updates in build-kernel.sh install."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

BUILD_KERNEL_SH = Path(__file__).resolve().parents[1] / "devops/kernel-dev/scripts/build-kernel.sh"
REAL_TOOLS = ("dirname", "tee")


def _write_exe(path: Path, body: str) -> None:
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(body)
    path.chmod(0o755)


def _prepare_env(
    root: Path,
    os_release: str,
    stubs: dict[str, str],
    *,
    arch: str = "x86_64",
    kernel_ver: str = "6.8.0-51-generic",
) -> tuple[dict[str, str], Path, Path, Path, Path]:
    bindir = root / "bin"
    bindir.mkdir()
    call_log = root / "calls.log"
    call_log.write_text("", encoding="utf-8", newline="\n")
    out_dir, work_dir, log_file = root / "rpmbuild", root / "upstream-kernel", root / "kernel-build.log"
    os_release_file = root / "os-release"
    os_release_file.write_text(os_release, encoding="utf-8", newline="\n")

    all_stubs = {
        "uname": f'#!/bin/sh\n[ "$1" = "-m" ] && echo {arch} || echo {kernel_ver}\n',
        "nproc": "#!/bin/sh\necho 4\n",
        "sudo": '#!/bin/sh\nexec "$@"\n',
        "make": f'#!/bin/sh\necho "make $*" >> "{call_log}"\n',
        "rpm": f'#!/bin/sh\necho "rpm $*" >> "{call_log}"\n',
        **stubs,
    }
    for name, body in all_stubs.items():
        _write_exe(bindir / name, body)
    for tool in REAL_TOOLS:
        real = shutil.which(tool)
        if real and not (bindir / tool).exists():
            os.symlink(real, bindir / tool)

    env = {
        "PATH": str(bindir),
        "HOME": str(root),
        "LC_ALL": "C",
        "TERM": "dumb",
        "OS_RELEASE_FILE": str(os_release_file),
        "OUTPUT_DIR": str(out_dir),
        "WORK_DIR": str(work_dir),
        "LOG_FILE": str(log_file),
    }
    return env, call_log, out_dir, work_dir, log_file


def _run(bash: str, cwd: Path, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [bash, str(BUILD_KERNEL_SH), *args],
        cwd=str(cwd),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        timeout=30,
    )


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "requires POSIX bash")
class KernelDevInstallGrubTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bash = shutil.which("bash") or "bash"

    def test_upstream_install_uses_update_grub_on_debian_ubuntu(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            log = root / "calls.log"
            env, call_log, _, work_dir, log_file = _prepare_env(
                root,
                'ID=ubuntu\nPRETTY_NAME="Ubuntu 24.04 LTS"\n',
                {
                    "update-grub": (
                        f'#!/bin/sh\necho "update-grub" >> "{log}"\n'
                        'echo "Generating grub configuration file ..."\n'
                    ),
                    "grub-mkconfig": f'#!/bin/sh\necho "grub-mkconfig $*" >> "{log}"\n',
                },
            )
            (work_dir / "linux-6.12.9").mkdir(parents=True)
            proc = _run(self.bash, root, env, "install", "upstream", "6.12.9")
            calls = call_log.read_text(encoding="utf-8").splitlines()
            log_text = log_file.read_text(encoding="utf-8")

        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(calls, ["make modules_install", "make install", "update-grub"])
        self.assertIn("Generating grub configuration file", log_text)
        self.assertIn("Upstream kernel installed", proc.stdout)
        self.assertIn("Reboot to use new kernel", proc.stdout)

    def test_upstream_install_falls_back_to_grub_mkconfig(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            env, call_log, _, work_dir, _ = _prepare_env(
                root,
                'ID=debian\nPRETTY_NAME="Debian GNU/Linux 12"\n',
                {"grub-mkconfig": f'#!/bin/sh\necho "grub-mkconfig $*" >> "{root / "calls.log"}"\n'},
            )
            (work_dir / "linux-6.12.9").mkdir(parents=True)
            proc = _run(self.bash, root, env, "install", "upstream", "6.12.9")
            calls = call_log.read_text(encoding="utf-8").splitlines()

        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(
            calls,
            ["make modules_install", "make install", "grub-mkconfig -o /boot/grub/grub.cfg"],
        )
        self.assertIn("Upstream kernel installed", proc.stdout)

    def test_srpm_and_upstream_prefer_grub2_mkconfig_on_rpm_hosts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            log = root / "calls.log"
            env, call_log, out_dir, work_dir, _ = _prepare_env(
                root,
                'ID="alinux"\nPRETTY_NAME="Alibaba Cloud Linux 4"\n',
                {
                    "grub2-mkconfig": f'#!/bin/sh\necho "grub2-mkconfig $*" >> "{log}"\n',
                    "update-grub": f'#!/bin/sh\necho "update-grub" >> "{log}"\n',
                },
                kernel_ver="6.6.102-5.3.1.alnx4.x86_64",
            )
            rpm_dir = out_dir / "RPMS/x86_64"
            rpm_dir.mkdir(parents=True)
            pkg = rpm_dir / "kernel-6.6.102.x86_64.rpm"
            pkg.write_text("rpm", encoding="utf-8")
            (work_dir / "linux-6.12.9").mkdir(parents=True)

            proc_srpm = _run(self.bash, root, env, "install", "srpm")
            srpm_calls = call_log.read_text(encoding="utf-8").splitlines()
            call_log.write_text("", encoding="utf-8", newline="\n")
            proc_up = _run(self.bash, root, env, "install", "upstream", "6.12.9")
            up_calls = call_log.read_text(encoding="utf-8").splitlines()

        self.assertEqual(proc_srpm.returncode, 0, proc_srpm.stdout + proc_srpm.stderr)
        self.assertEqual(srpm_calls, [f"rpm -ivh {pkg}", "grub2-mkconfig -o /boot/grub2/grub.cfg"])
        self.assertEqual(proc_up.returncode, 0, proc_up.stdout + proc_up.stderr)
        self.assertEqual(
            up_calls,
            ["make modules_install", "make install", "grub2-mkconfig -o /boot/grub2/grub.cfg"],
        )

    def test_install_fails_when_no_grub_tool_is_installed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            env, call_log, _, work_dir, _ = _prepare_env(
                root, 'ID=ubuntu\nPRETTY_NAME="Ubuntu 24.04 LTS"\n', {}
            )
            (work_dir / "linux-6.12.9").mkdir(parents=True)
            proc = _run(self.bash, root, env, "install", "upstream", "6.12.9")
            calls = call_log.read_text(encoding="utf-8").splitlines()

        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertEqual(calls, ["make modules_install", "make install"])
        self.assertIn(
            "No supported GRUB update command found (grub2-mkconfig, update-grub, or grub-mkconfig).",
            proc.stderr,
        )
        self.assertNotIn("Upstream kernel installed", proc.stdout)
        self.assertNotIn("Reboot to use new kernel", proc.stdout)

    def test_install_propagates_grub_command_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            env, _, _, work_dir, log_file = _prepare_env(
                root,
                'ID=ubuntu\nPRETTY_NAME="Ubuntu 24.04 LTS"\n',
                {"update-grub": '#!/bin/sh\necho "grub-probe: error: disk not found" >&2\nexit 1\n'},
            )
            (work_dir / "linux-6.12.9").mkdir(parents=True)
            proc = _run(self.bash, root, env, "install", "upstream", "6.12.9")
            log_text = log_file.read_text(encoding="utf-8")

        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("grub-probe: error: disk not found", log_text)
        self.assertNotIn("Upstream kernel installed", proc.stdout)
        self.assertNotIn("Reboot to use new kernel", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
