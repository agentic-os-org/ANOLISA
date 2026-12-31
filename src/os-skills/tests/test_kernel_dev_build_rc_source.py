#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""CLI regression tests for upstream -rc source URLs and archives in build-kernel.sh."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

BUILD_KERNEL_SH = Path(__file__).resolve().parents[1] / "devops/kernel-dev/scripts/build-kernel.sh"
REAL_TOOLS = (
    "awk", "cat", "cp", "cut", "dirname", "grep", "ls",
    "mkdir", "mktemp", "mv", "rm", "sed", "tee", "tr",
)


def _write_exe(path: Path, body: str) -> None:
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(body)
    path.chmod(0o755)


def _prepare_env(
    root: Path,
    *,
    arch: str = "x86_64",
    kernel_ver: str = "6.6.102-5.3.1.alnx4.x86_64",
) -> tuple[dict[str, str], Path, Path]:
    bindir = root / "bin"
    bindir.mkdir()
    call_log = root / "calls.log"
    call_log.write_text("", encoding="utf-8", newline="\n")
    out_dir, work_dir, log_file = root / "rpmbuild", root / "upstream-kernel", root / "build.log"
    os_release = root / "os-release"
    os_release.write_text(
        'ID="alinux"\nPRETTY_NAME="Alibaba Cloud Linux 4"\n', encoding="utf-8", newline="\n"
    )

    stubs = {
        "uname": f'#!/bin/sh\n[ "$1" = "-m" ] && echo {arch} || echo {kernel_ver}\n',
        "nproc": "#!/bin/sh\necho 4\n",
        "sudo": '#!/bin/sh\nexec "$@"\n',
        "yum": f'#!/bin/sh\necho "yum $*" >> "{call_log}"\n',
        "wget": (
            "#!/bin/sh\n"
            f'echo "wget $*" >> "{call_log}"\n'
            'url="$2"; base="${url##*/}"\n'
            'printf "archive:%s\\n" "$url" > "$base"\n'
        ),
        "tar": (
            "#!/bin/sh\n"
            f'echo "tar $*" >> "{call_log}"\n'
            'base="${2##*/}"; dir="${base%.tar.gz}"; dir="${dir%.tar.xz}"\n'
            'mkdir -p "$dir"\n'
            'printf "VERSION = 6\\n" > "$dir/Makefile"\n'
            ': > "$dir/extracted"\n'
        ),
        "make": f'#!/bin/sh\necho "make $(pwd) $*" >> "{call_log}"\n',
        "grub2-mkconfig": f'#!/bin/sh\necho "grub2-mkconfig $*" >> "{call_log}"\n',
    }
    for name, body in stubs.items():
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
        "OS_RELEASE_FILE": str(os_release),
        "OUTPUT_DIR": str(out_dir),
        "WORK_DIR": str(work_dir),
        "LOG_FILE": str(log_file),
    }
    return env, call_log, work_dir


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
class KernelDevBuildRcSourceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bash = shutil.which("bash") or "bash"

    def test_upstream_rc_downloads_torvalds_tar_gz_and_builds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            env, call_log, work_dir = _prepare_env(root)
            proc = _run(self.bash, root, env, "upstream", "6.13-rc1", "2", "defconfig")
            calls = call_log.read_text(encoding="utf-8").splitlines()
            tarball, src_dir = work_dir / "linux-6.13-rc1.tar.gz", work_dir / "linux-6.13-rc1"

            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertTrue(tarball.is_file())
            self.assertFalse((work_dir / "linux-6.13-rc1.tar.xz").exists())
            self.assertIn("wget -q https://git.kernel.org/torvalds/t/linux-6.13-rc1.tar.gz", calls)
            self.assertIn(f"tar -xf {tarball}", calls)
            self.assertIn(f"make {src_dir} defconfig", calls)
            self.assertIn(f"make {src_dir} -j2 bzImage", calls)
            self.assertIn(f"make {src_dir} -j2 modules", calls)

    def test_upstream_rc_reuses_cached_tar_gz_and_refreshes_incomplete_tree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            env, call_log, work_dir = _prepare_env(root)
            src_dir = work_dir / "linux-7.0-rc2"
            src_dir.mkdir(parents=True)
            (src_dir / "Makefile").write_text("VERSION = 7\n", encoding="utf-8")
            tarball = work_dir / "linux-7.0-rc2.tar.gz"
            tarball.write_text("cached-rc-archive", encoding="utf-8")

            proc_cached = _run(self.bash, root, env, "upstream", "7.0-rc2", "2", "defconfig")
            cached_calls = call_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(proc_cached.returncode, 0, proc_cached.stdout + proc_cached.stderr)
            self.assertFalse(any(line.startswith(("wget ", "tar ")) for line in cached_calls))

            (src_dir / "Makefile").unlink()
            call_log.write_text("", encoding="utf-8", newline="\n")
            proc_refresh = _run(self.bash, root, env, "upstream", "7.0-rc2", "2", "defconfig")
            refresh_calls = call_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(proc_refresh.returncode, 0, proc_refresh.stdout + proc_refresh.stderr)
            self.assertFalse(any(line.startswith("wget ") for line in refresh_calls))
            self.assertIn(f"tar -xf {tarball}", refresh_calls)
            self.assertTrue((src_dir / "extracted").is_file())

    def test_upstream_stable_versions_keep_cdn_tar_xz_urls(self) -> None:
        for version, expected_url in (
            ("7.4", "https://cdn.kernel.org/pub/linux/kernel/v7.x/linux-7.4.tar.xz"),
            ("6.12.9", "https://cdn.kernel.org/pub/linux/kernel/v6.x/linux-6.12.9.tar.xz"),
        ):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                env, call_log, work_dir = _prepare_env(root)
                proc = _run(self.bash, root, env, "upstream", version, "2", "defconfig")
                calls = call_log.read_text(encoding="utf-8").splitlines()
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn(f"wget -q {expected_url}", calls)
                self.assertTrue((work_dir / f"linux-{version}.tar.xz").is_file())

    def test_invalid_rc_versions_rejected_before_deps_or_install(self) -> None:
        for bad_ver in ("6.13.1-rc1", "6.13-rc0", "6.13-rc01", "6.13-rc"):
            with self.subTest(version=bad_ver), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                env, call_log, _ = _prepare_env(root)
                for args in (("upstream", bad_ver, "2", "defconfig"), ("install", "upstream", bad_ver)):
                    proc = _run(self.bash, root, env, *args)
                    self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                    self.assertIn("Invalid kernel version", proc.stdout + proc.stderr)
                    self.assertEqual(call_log.read_text(encoding="utf-8"), "")

    def test_install_upstream_accepts_valid_rc_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            env, call_log, work_dir = _prepare_env(root)
            src_dir = work_dir / "linux-6.13-rc1"
            src_dir.mkdir(parents=True)

            proc = _run(self.bash, root, env, "install", "upstream", "6.13-rc1")
            calls = call_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(
                calls,
                [
                    f"make {src_dir} modules_install",
                    f"make {src_dir} install",
                    "grub2-mkconfig -o /boot/grub2/grub.cfg",
                ],
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
