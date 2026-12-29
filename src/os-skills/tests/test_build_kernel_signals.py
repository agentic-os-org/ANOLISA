#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""POSIX signal reaping and staging cleanup tests for build-kernel.sh."""

from __future__ import annotations

import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Dict, List, Optional, Tuple

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "devops/kernel-dev/scripts/build-kernel.sh"
BASH = shutil.which("bash")
SIGNALS = ((signal.SIGTERM, 143), (signal.SIGINT, 130), (signal.SIGHUP, 129))
RPM_STUB = (
    'case "$1" in\n'
    '  -qp) echo "kernel-6.6.102-5.2.alnx4:1" ;;\n'
    '  -qpl) echo kernel.spec ;;\n'
    '  -ivh) : ;;\n'
    '  *) exit 1 ;;\n'
    'esac\n'
)


def _reset_signals() -> None:
    for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, signal.SIG_DFL)


def _write_stub(bin_dir: Path, name: str, body: str) -> None:
    path = bin_dir / name
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _write_pkg_manager_stubs(bin_dir: Path) -> None:
    for name in ("apt-get", "dpkg-query", "dnf", "yum"):
        _write_stub(bin_dir, name, "exit 0\n")
    _write_stub(bin_dir, "sudo", 'exec "$@"\n')


def _read_pid(path: Path) -> Optional[int]:
    if not path.exists():
        return None
    raw = path.read_text(encoding="utf-8").strip()
    return int(raw) if raw.isdigit() else None


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _force_kill(pid: Optional[int]) -> None:
    if pid is not None and pid > 1:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def _blocking_worker(
    trigger: str = "true",
    *,
    stubborn_child: bool = False,
    stubborn_leader: bool = False,
    coop_leader: bool = False,
    pre_block: str = "",
) -> str:
    leader_trap = "trap '' TERM\n" if stubborn_leader else ("trap 'exit 143' TERM\n" if coop_leader else "")
    if stubborn_child:
        spawn = (
            "sh -c 'trap \"\" TERM; printf \"%s\\n\" \"$$\" > \"$CHILD_PID_FILE\"; "
            ": > \"$READY_FILE\"; exec sleep 30' &\nchild_pid=$!\n"
        )
    else:
        spawn = (
            'sleep 30 &\nchild_pid=$!\n'
            'printf "%s\\n" "$child_pid" > "$CHILD_PID_FILE"\n: > "$READY_FILE"\n'
        )
    return (
        f"if {trigger}; then\n{pre_block}"
        '  printf "%s\\n" "$$" > "$WORKER_PID_FILE"\n'
        f"  {leader_trap}  {spawn}  wait \"$child_pid\"\n  exit 0\nfi\n"
    )


@unittest.skipUnless(os.name == "posix" and BASH, "requires POSIX and Bash")
class BuildKernelSignalTests(unittest.TestCase):
    """Verify HUP/INT/TERM reap build workers and clean upstream staging dirs."""

    def setUp(self) -> None:
        self._cleanup_pids: List[Optional[int]] = []

    def tearDown(self) -> None:
        for pid in self._cleanup_pids:
            _force_kill(pid)
        self._cleanup_pids.clear()

    def _base_env(self, root: Path, bin_dir: Path, extra_path: str = "") -> Dict[str, str]:
        parts = [str(bin_dir)] + ([extra_path] if extra_path else []) + ["/usr/bin", "/bin"]
        return {
            "HOME": str(root),
            "PATH": ":".join(parts),
            "WORKER_PID_FILE": str(root / "worker.pid"),
            "CHILD_PID_FILE": str(root / "child.pid"),
            "READY_FILE": str(root / "ready"),
            "CONTINUE_FILE": str(root / "continue"),
        }

    def _assert_dead(self, pid: Optional[int], label: str) -> None:
        self.assertIsNotNone(pid, f"missing recorded PID for {label}")
        assert pid is not None
        deadline = time.monotonic() + 0.3
        while _pid_alive(pid) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertFalse(_pid_alive(pid), f"{label} (PID {pid}) survived signal")

    def _run_and_signal(
        self,
        cmd: List[str],
        root: Path,
        env: Dict[str, str],
        sig: signal.Signals,
        *,
        use_pipes: bool = False,
        release_continue: bool = False,
        timeout: float = 5.0,
    ) -> Tuple[int, str, str, Optional[int], Optional[int], float]:
        ready = Path(env["READY_FILE"])
        worker_file, child_file = Path(env["WORKER_PID_FILE"]), Path(env["CHILD_PID_FILE"])
        out_path, err_path = root / "stdout.log", root / "stderr.log"
        worker_pid = child_pid = None
        out_fh = err_fh = proc = None
        try:
            if use_pipes:
                stdout_dest = stderr_dest = subprocess.PIPE
            else:
                out_fh = out_path.open("w+", encoding="utf-8")
                err_fh = err_path.open("w+", encoding="utf-8")
                stdout_dest, stderr_dest = out_fh, err_fh
            proc = subprocess.Popen(
                cmd, cwd=root, env=env, stdin=subprocess.DEVNULL,
                stdout=stdout_dest, stderr=stderr_dest, text=True, preexec_fn=_reset_signals,
            )
            deadline = time.monotonic() + 10.0
            while not ready.exists() and time.monotonic() < deadline and proc.poll() is None:
                time.sleep(0.02)
            self.assertTrue(ready.exists(), f"worker never reached ready point (rc={proc.poll()})")
            worker_pid, child_pid = _read_pid(worker_file), _read_pid(child_file)

            t0 = time.monotonic()
            os.kill(proc.pid, sig)
            if release_continue:
                Path(env["CONTINUE_FILE"]).write_text("go\n", encoding="utf-8")
            try:
                if use_pipes:
                    stdout, stderr = proc.communicate(timeout=timeout)
                    rc = proc.returncode
                else:
                    rc = proc.wait(timeout=timeout)
                    assert out_fh is not None and err_fh is not None
                    out_fh.flush()
                    err_fh.flush()
                    stdout = out_path.read_text(encoding="utf-8")
                    stderr = err_path.read_text(encoding="utf-8")
            except subprocess.TimeoutExpired:
                self.fail(f"{sig.name}: process or pipe hung past {timeout}s")
            return rc, stdout, stderr, worker_pid, child_pid, time.monotonic() - t0
        finally:
            self._cleanup_pids.extend([child_pid or _read_pid(child_file), worker_pid or _read_pid(worker_file)])
            if proc is not None and proc.poll() is None:
                proc.kill()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
            for fh in (proc.stdout if proc else None, proc.stderr if proc else None, out_fh, err_fh):
                if fh is not None:
                    fh.close()

    def _setup_srpm_tree(self, root: Path, bin_dir: Path, rpmbuild_body: str) -> Path:
        out_dir = root / "rpmbuild"
        (out_dir / "SRPMS").mkdir(parents=True)
        (out_dir / "SPECS").mkdir(parents=True)
        (out_dir / "SRPMS" / "kernel-6.6.102-5.2.alnx4.src.rpm").write_bytes(b"srpm")
        _write_stub(bin_dir, "nproc", "echo 2\n")
        _write_stub(bin_dir, "rpm", RPM_STUB)
        _write_stub(bin_dir, "rpmbuild", rpmbuild_body)
        return out_dir

    def test_build_srpm_signals_reap_workers_and_escalate_sigkill(self) -> None:
        cases = (
            ("HUP", signal.SIGHUP, 129, False, False, False, False),
            ("INT", signal.SIGINT, 130, False, False, False, False),
            ("TERM", signal.SIGTERM, 143, False, False, False, False),
            ("stubborn_leader", signal.SIGTERM, 143, True, True, False, True),
            ("coop_leader_stubborn_child", signal.SIGTERM, 143, True, False, True, True),
        )
        for label, sig, expected_rc, stubborn_child, stubborn_leader, coop_leader, use_pipes in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as td:
                root, bin_dir = Path(td), Path(td) / "bin"
                bin_dir.mkdir()
                body = (
                    _blocking_worker(
                        '[ "$1" = "-bc" ]', stubborn_child=stubborn_child,
                        stubborn_leader=stubborn_leader, coop_leader=coop_leader,
                    )
                    + "exit 0\n"
                )
                out_dir = self._setup_srpm_tree(root, bin_dir, body)
                env = self._base_env(root, bin_dir)
                env.update({"OUTPUT_DIR": str(out_dir), "LOG_FILE": str(root / "srpm.log")})
                cmd = [
                    BASH, "-c",
                    f'source "{SCRIPT}"; KERNEL_VERSION="6.6.102-5.2.alnx4"; PARALLEL_JOBS=2; ARCH=x86_64; build_srpm',
                ]
                rc, stdout, stderr, worker_pid, child_pid, elapsed = self._run_and_signal(
                    cmd, root, env, sig, use_pipes=use_pipes
                )
                self.assertEqual(rc, expected_rc, stdout + stderr)
                self.assertLess(elapsed, 5.0)
                self._assert_dead(worker_pid, "rpmbuild")
                self._assert_dead(child_pid, "rpmbuild child")
                self.assertNotIn("SRPM build completed", stdout)

    def test_build_upstream_signals_reap_make_and_stubborn_children(self) -> None:
        targets = (("bzImage", False, False, False), ("modules", True, True, True))
        for target, stubborn_child, coop_leader, use_pipes in targets:
            make_body = (
                _blocking_worker(
                    f'case " $* " in *" {target} "*) true ;; *) false ;; esac',
                    stubborn_child=stubborn_child, coop_leader=coop_leader,
                )
                + "exit 0\n"
            )
            for sig, expected_rc in SIGNALS:
                with self.subTest(target=target, signal=sig.name), tempfile.TemporaryDirectory() as td:
                    root, bin_dir, work_dir = Path(td), Path(td) / "bin", Path(td) / "work"
                    bin_dir.mkdir()
                    src_dir = work_dir / "linux-6.13.4"
                    src_dir.mkdir(parents=True)
                    (work_dir / "linux-6.13.4.tar.xz").write_bytes(b"cached")
                    (src_dir / "Makefile").write_text("VERSION = 6\n", encoding="utf-8")
                    _write_stub(bin_dir, "nproc", "echo 2\n")
                    _write_stub(bin_dir, "make", make_body)
                    env = self._base_env(root, bin_dir)
                    env.update({"WORK_DIR": str(work_dir), "LOG_FILE": str(root / "upstream.log")})
                    cmd = [
                        BASH, "-c",
                        f'source "{SCRIPT}"; KERNEL_VERSION="6.13.4"; PARALLEL_JOBS=2; '
                        'CONFIG_TYPE="defconfig"; IMAGE_TARGET="bzImage"; '
                        'IMAGE_PATH="arch/x86/boot/bzImage"; build_upstream',
                    ]
                    rc, stdout, stderr, worker_pid, child_pid, elapsed = self._run_and_signal(
                        cmd, root, env, sig, use_pipes=use_pipes
                    )
                    self.assertEqual(rc, expected_rc, stdout + stderr)
                    self.assertLess(elapsed, 5.0)
                    self._assert_dead(worker_pid, f"make {target}")
                    self._assert_dead(child_pid, f"make {target} child")
                    self.assertNotIn("Upstream build completed", stdout)

    def test_prepare_upstream_source_signals_during_wget_and_tar(self) -> None:
        phases = (
            ("wget", '  printf partial > linux-6.13.4.tar.xz\n', False),
            ("tar", '  mkdir -p linux-6.13.4 && printf partial > linux-6.13.4/broken\n', True),
        )
        for tool, pre_block, has_tarball in phases:
            body = _blocking_worker("true", stubborn_child=True, pre_block=pre_block)
            for sig, expected_rc in SIGNALS:
                with self.subTest(phase=tool, signal=sig.name), tempfile.TemporaryDirectory() as td:
                    root, bin_dir = Path(td), Path(td) / "bin"
                    bin_dir.mkdir()
                    work_dir = root / "work with spaces"
                    existing = work_dir / "linux-6.13.4"
                    existing.mkdir(parents=True)
                    (existing / ".config").write_bytes(b"keep-my-config")
                    tarball = work_dir / "linux-6.13.4.tar.xz"
                    if has_tarball:
                        tarball.write_bytes(b"cached-archive")
                    _write_stub(bin_dir, "nproc", "echo 2\n")
                    _write_stub(bin_dir, tool, body)
                    env = self._base_env(root, bin_dir)
                    env["WORK_DIR"] = str(work_dir)
                    cmd = [
                        BASH, "-c",
                        f'source "{SCRIPT}"; prepare_upstream_source 6.13.4 https://example.invalid/linux-6.13.4.tar.xz',
                    ]
                    rc, stdout, stderr, worker_pid, child_pid, _ = self._run_and_signal(cmd, root, env, sig)
                    self.assertEqual(rc, expected_rc, stdout + stderr)
                    self._assert_dead(worker_pid, tool)
                    self._assert_dead(child_pid, f"{tool} child")
                    self.assertEqual(list(work_dir.glob(".linux-*")), [])
                    self.assertEqual((existing / ".config").read_bytes(), b"keep-my-config")
                    if has_tarball:
                        self.assertEqual(tarball.read_bytes(), b"cached-archive")
                    else:
                        self.assertFalse(tarball.exists())

    def test_prepare_upstream_source_signal_during_swap_restores_backup(self) -> None:
        for sig, expected_rc in SIGNALS:
            with self.subTest(signal=sig.name), tempfile.TemporaryDirectory() as td:
                root, bin_dir, work_dir = Path(td), Path(td) / "bin", Path(td) / "work"
                bin_dir.mkdir()
                existing = work_dir / "linux-6.13.4"
                existing.mkdir(parents=True)
                (existing / ".config").write_bytes(b"precious-config")
                (work_dir / "linux-6.13.4.tar.xz").write_bytes(b"cached-archive")
                _write_stub(bin_dir, "nproc", "echo 2\n")
                _write_stub(bin_dir, "tar", 'mkdir -p linux-6.13.4 && printf "VERSION = 6\\n" > linux-6.13.4/Makefile\n')
                env = self._base_env(root, bin_dir)
                env["WORK_DIR"] = str(work_dir)
                script = (
                    f'source "{SCRIPT}"\n'
                    'mv() { command mv "$@" || return $?; case "${!#}" in */previous) '
                    ': > "$READY_FILE"; while [ ! -f "$CONTINUE_FILE" ]; do sleep 0.02; done ;; esac; }\n'
                    "prepare_upstream_source 6.13.4 https://example.invalid/linux-6.13.4.tar.xz\n"
                )
                rc, stdout, stderr, _, _, _ = self._run_and_signal(
                    [BASH, "-c", script], root, env, sig, release_continue=True
                )
                self.assertEqual(rc, expected_rc, stdout + stderr)
                self.assertTrue(existing.is_dir(), "previous tree was not restored")
                self.assertEqual((existing / ".config").read_bytes(), b"precious-config")
                self.assertFalse((existing / "Makefile").exists())
                self.assertEqual(list(work_dir.glob(".linux-*")), [])

    def test_cli_upstream_signal_during_wget_reaps_and_cleans_stage(self) -> None:
        for mode in ("default_path", "ubuntu_like_path"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as td:
                root, bin_dir, work_dir = Path(td), Path(td) / "bin", Path(td) / "work"
                bin_dir.mkdir()
                os_release = root / "os-release"
                os_release.write_text('ID=alinux\nPRETTY_NAME="Alinux4"\n', encoding="utf-8")
                _write_stub(bin_dir, "nproc", "echo 2\n")
                _write_stub(bin_dir, "uname", 'if [ "$1" = "-m" ]; then echo x86_64; else echo 6.6.102-5.2.alnx4.x86_64; fi\n')
                _write_pkg_manager_stubs(bin_dir)
                _write_stub(bin_dir, "wget", _blocking_worker("true", stubborn_child=True))
                extra_path = ""
                if mode == "ubuntu_like_path":
                    fake_ubuntu = root / "ubuntu-bin"
                    fake_ubuntu.mkdir()
                    _write_stub(fake_ubuntu, "apt-get", "exit 100\n")
                    _write_stub(fake_ubuntu, "dpkg-query", "exit 100\n")
                    extra_path = str(fake_ubuntu)
                env = self._base_env(root, bin_dir, extra_path=extra_path)
                env.update({
                    "WORK_DIR": str(work_dir), "OUTPUT_DIR": str(root / "rpmbuild"),
                    "LOG_FILE": str(root / "build.log"), "OS_RELEASE_FILE": str(os_release),
                })
                rc, stdout, stderr, worker_pid, child_pid, _ = self._run_and_signal(
                    [BASH, str(SCRIPT), "upstream", "6.13.4", "2", "defconfig"], root, env, signal.SIGTERM
                )
                self.assertEqual(rc, 143, stdout + stderr)
                self._assert_dead(worker_pid, "cli wget")
                self._assert_dead(child_pid, "cli wget child")
                self.assertEqual(list(work_dir.glob(".linux-*")), [])

    def test_happy_paths_and_caller_trap_preservation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root, bin_dir, work_dir = Path(td), Path(td) / "bin", Path(td) / "work"
            bin_dir.mkdir()
            work_dir.mkdir()
            out_dir = self._setup_srpm_tree(root, bin_dir, 'echo "rpmbuild $*"\n')
            _write_stub(bin_dir, "wget", 'printf archive > linux-6.13.4.tar.xz\n')
            _write_stub(bin_dir, "tar", 'mkdir -p linux-6.13.4 && printf "VERSION = 6\\n" > linux-6.13.4/Makefile\n')
            _write_stub(
                bin_dir, "make",
                'echo "make $*"\nif [ "${FAIL_MAKE:-0}" = "1" ]; then '
                'case " $* " in *" bzImage "*) exit 2 ;; esac; fi\n',
            )
            env = self._base_env(root, bin_dir)
            env.update({"OUTPUT_DIR": str(out_dir), "WORK_DIR": str(work_dir), "LOG_FILE": str(root / "build.log")})
            body = f"""
                set -eo pipefail
                trap 'echo caller_int' INT
                trap 'echo caller_term' TERM
                before=$(trap -p HUP INT TERM)
                source "{SCRIPT}"
                [ "$(trap -p HUP INT TERM)" = "$before" ] || exit 91
                start_pwd="$PWD"
                prepare_upstream_source 6.13.4 https://example.invalid/linux-6.13.4.tar.xz
                [ "$PWD" = "$start_pwd" ] || exit 92
                [ "$(trap -p HUP INT TERM)" = "$before" ] || exit 93
                KERNEL_VERSION="6.13.4" PARALLEL_JOBS=2 CONFIG_TYPE="defconfig" \
                    IMAGE_TARGET="bzImage" IMAGE_PATH="arch/x86/boot/bzImage" build_upstream
                [ "$(trap -p HUP INT TERM)" = "$before" ] || exit 94
                set +e
                FAIL_MAKE=1 KERNEL_VERSION="6.13.4" PARALLEL_JOBS=2 CONFIG_TYPE="defconfig" \
                    IMAGE_TARGET="bzImage" IMAGE_PATH="arch/x86/boot/bzImage" build_upstream
                fail_rc=$?
                set -e
                [ "$fail_rc" -eq 2 ] || exit 95
                [ "$(trap -p HUP INT TERM)" = "$before" ] || exit 96
                KERNEL_VERSION="6.6.102-5.2.alnx4" PARALLEL_JOBS=2 ARCH="x86_64" build_srpm
                [ "$(trap -p HUP INT TERM)" = "$before" ] || exit 97
            """
            res = subprocess.run(
                [BASH, "-c", body], cwd=root, env=env, stdin=subprocess.DEVNULL,
                capture_output=True, text=True, timeout=30, preexec_fn=_reset_signals,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            log_text = (root / "build.log").read_text(encoding="utf-8")
            for expected in ("-j2 bzImage", "-j2 modules", "rpmbuild -bp kernel.spec", "rpmbuild -bc kernel.spec"):
                self.assertIn(expected, log_text)
            self.assertEqual(list(work_dir.glob(".linux-*")), [])


if __name__ == "__main__":
    unittest.main()
