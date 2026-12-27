#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""CLI regression tests for interactive menuconfig TTY handling in build-kernel.sh."""

import errno
import os
import selectors
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

try:
    import pty
except ImportError:  # pragma: no cover - Windows
    pty = None

BUILD_KERNEL_SH = Path(__file__).resolve().parents[1] / "devops/kernel-dev/scripts/build-kernel.sh"
REAL_TOOLS = (
    "awk", "bash", "cat", "cp", "cut", "dirname", "grep", "make",
    "mkdir", "mktemp", "mv", "rm", "sed", "sh", "tee", "tr",
)

# Mimic Kconfig mconf: require a real TTY on stdin and stdout, emit a TUI escape
# sequence to stdout, and honor MENUCONFIG_RC so aborts stop compilation.
KBUILD_MENUCONFIG_MAKEFILE = (
    ".PHONY: defconfig tinyconfig menuconfig bzImage Image modules\n"
    "menuconfig:\n"
    '\t@if [ ! -t 0 ] || [ ! -t 1 ]; then echo "mconf: not a tty" >&2; exit 42; fi\n'
    '\t@echo "target:menuconfig cc=$(CC) tty=yes" >> "$(MAKE_LOG)"\n'
    '\t@printf "\\033[2Jmenuconfig-tui-frame\\n"\n'
    '\t@exit "$${MENUCONFIG_RC:-0}"\n'
    "defconfig tinyconfig:\n"
    '\t@echo "target:$@ cc=$(CC)" >> "$(MAKE_LOG)" && echo "configured:$@"\n'
    "bzImage Image:\n"
    '\t@echo "target:$@" >> "$(MAKE_LOG)" && echo "compiled:$@"\n'
    "modules:\n"
    '\t@echo "target:$@" >> "$(MAKE_LOG)" && echo "compiled:modules"\n'
)


def _write_file(path: Path, body: str, executable: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(body)
    if executable:
        path.chmod(0o755)


def _prepare_env(
    root: Path, *, seed_source: bool = True, with_ccache: bool = False, menuconfig_rc: int = 0
) -> tuple[dict[str, str], Path, Path, Path, Path]:
    bindir, work_dir = root / "bin", root / "upstream-kernel"
    bindir.mkdir(parents=True)
    work_dir.mkdir(parents=True)
    make_log, build_log = root / "make.log", root / "build.log"
    yum_marker, wget_marker, os_release = root / "yum.called", root / "wget.called", root / "os-release"
    _write_file(make_log, "")
    _write_file(os_release, 'ID="alinux"\nPRETTY_NAME="Alibaba Cloud Linux 4"\n')
    if seed_source:
        src_dir = work_dir / "linux-6.12.9"
        src_dir.mkdir(parents=True)
        _write_file(work_dir / "linux-6.12.9.tar.xz", "cached\n")
        _write_file(src_dir / "Makefile", KBUILD_MENUCONFIG_MAKEFILE)

    stubs = {
        "uname": '#!/bin/sh\n[ "$1" = "-m" ] && echo x86_64 || echo 6.6.102-5.3.alnx4.x86_64\n',
        "nproc": "#!/bin/sh\necho 4\n",
        "sudo": '#!/bin/sh\nexec "$@"\n',
        "yum": f'#!/bin/sh\necho "$*" >> "{yum_marker}"\nexit 0\n',
        "wget": f'#!/bin/sh\necho "$*" >> "{wget_marker}"\nexit 99\n',
    }
    if with_ccache:
        stubs["ccache"] = "#!/bin/sh\nexit 0\n"
    for name, body in stubs.items():
        _write_file(bindir / name, body, executable=True)
    for tool in REAL_TOOLS:
        resolved = shutil.which(tool)
        if resolved is None:
            raise RuntimeError(f"missing required POSIX tool: {tool}")
        (bindir / tool).symlink_to(resolved)

    env = {
        "PATH": str(bindir), "HOME": str(root), "TMPDIR": str(root),
        "LC_ALL": "C", "TERM": "xterm-256color", "OS_RELEASE_FILE": str(os_release),
        "OUTPUT_DIR": str(root / "rpmbuild"), "WORK_DIR": str(work_dir),
        "LOG_FILE": str(build_log), "MAKE_LOG": str(make_log), "MENUCONFIG_RC": str(menuconfig_rc),
    }
    return env, make_log, build_log, yum_marker, wget_marker


def _run_with_tty_config(
    bash: str, cwd: Path, env: dict[str, str], *args: str, stdin_tty: bool, stdout_tty: bool
) -> tuple[int, str, str]:
    """Run build-kernel.sh with explicit stdin/stdout TTY attachment."""
    assert pty is not None
    master_fd, slave_fd = pty.openpty()
    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    proc = None
    try:
        proc = subprocess.Popen(
            [bash, str(BUILD_KERNEL_SH), *args], cwd=str(cwd), env=env,
            stdin=slave_fd if stdin_tty else subprocess.DEVNULL,
            stdout=slave_fd if stdout_tty else subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        os.close(slave_fd)
        slave_fd = -1
        with selectors.DefaultSelector() as sel:
            sel.register(master_fd if stdout_tty else proc.stdout.fileno(), selectors.EVENT_READ, "out")
            sel.register(proc.stderr.fileno(), selectors.EVENT_READ, "err")
            while sel.get_map():
                for key, _ in sel.select(timeout=0.5):
                    try:
                        data = os.read(key.fd, 4096)
                    except OSError as exc:
                        if exc.errno != errno.EIO:
                            raise
                        data = b""
                    if not data:
                        sel.unregister(key.fd)
                    else:
                        (out_chunks if key.data == "out" else err_chunks).append(data)
        rc = proc.wait(timeout=30)
    finally:
        if slave_fd >= 0:
            os.close(slave_fd)
        os.close(master_fd)
        if proc is not None:
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()
    return rc, b"".join(out_chunks).decode("utf-8", errors="replace"), b"".join(err_chunks).decode("utf-8", errors="replace")


def _run_noninteractive(bash: str, cwd: Path, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [bash, str(BUILD_KERNEL_SH), *args], cwd=str(cwd), env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", timeout=30,
    )


@unittest.skipUnless(
    os.name == "posix" and pty is not None and shutil.which("bash") and shutil.which("make"),
    "requires POSIX bash, GNU make, and pty",
)
class KernelDevBuildMenuconfigTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bash = shutil.which("bash") or "bash"

    def test_menuconfig_runs_directly_on_tty_without_polluting_build_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            env, make_log, build_log, _, _ = _prepare_env(root, with_ccache=True)
            rc, stdout, stderr = _run_with_tty_config(
                self.bash, root, env, "upstream", "6.12.9", "2", "menuconfig", stdin_tty=True, stdout_tty=True
            )
            self.assertEqual(rc, 0, stdout + stderr)
            targets, log_text = make_log.read_text(encoding="utf-8").splitlines(), build_log.read_text(encoding="utf-8")

        self.assertEqual(targets, ["target:menuconfig cc=ccache gcc tty=yes", "target:bzImage", "target:modules"])
        self.assertIn("menuconfig-tui-frame", stdout)
        self.assertNotIn("menuconfig-tui-frame", log_text)
        self.assertIn("compiled:bzImage", log_text)
        self.assertIn("compiled:modules", log_text)

    def test_menuconfig_nonzero_exit_aborts_before_compilation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            env, make_log, _, _, _ = _prepare_env(root, menuconfig_rc=2)
            rc, stdout, stderr = _run_with_tty_config(
                self.bash, root, env, "upstream", "6.12.9", "2", "menuconfig", stdin_tty=True, stdout_tty=True
            )
            targets = make_log.read_text(encoding="utf-8").splitlines()

        self.assertEqual(rc, 2, stdout + stderr)
        self.assertEqual(len(targets), 1, targets)
        self.assertTrue(targets[0].startswith("target:menuconfig "), targets)

    def test_menuconfig_non_interactive_and_half_piped_fail_fast(self) -> None:
        for label, stdin_tty, stdout_tty in (
            ("non_interactive", False, False), ("piped_stdout", True, False), ("redirected_stdin", False, True),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                env, make_log, _, yum_marker, wget_marker = _prepare_env(root, seed_source=False)
                if not stdin_tty and not stdout_tty:
                    proc = _run_noninteractive(self.bash, root, env, "upstream", "6.12.9", "2", "menuconfig")
                    rc, stdout, stderr = proc.returncode, proc.stdout, proc.stderr
                else:
                    rc, stdout, stderr = _run_with_tty_config(
                        self.bash, root, env, "upstream", "6.12.9", "2", "menuconfig",
                        stdin_tty=stdin_tty, stdout_tty=stdout_tty,
                    )
                self.assertEqual(rc, 1, stdout + stderr)
                self.assertIn("interactive terminal", stderr)
                self.assertIn("defconfig, tinyconfig, or current", stderr)
                self.assertFalse(yum_marker.exists())
                self.assertFalse(wget_marker.exists())
                self.assertEqual(make_log.read_text(encoding="utf-8"), "")

    def test_non_interactive_defconfig_still_works_without_tty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            env, make_log, build_log, _, _ = _prepare_env(root)
            proc = _run_noninteractive(self.bash, root, env, "upstream", "6.12.9", "2", "defconfig")
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(
                [line.split()[0] for line in make_log.read_text(encoding="utf-8").splitlines()],
                ["target:defconfig", "target:bzImage", "target:modules"],
            )
            self.assertIn("configured:defconfig", build_log.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
