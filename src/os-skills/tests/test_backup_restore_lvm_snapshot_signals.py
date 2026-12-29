#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""POSIX signal cleanup regression tests for lvm_snapshot_backup.sh."""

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

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "system-admin/backup-restore/scripts/lvm_snapshot_backup.sh"
BASH = shutil.which("bash")
ARCHIVE = "system_snap_20261226_120000.tar.gz"
BLOCKING_TAR = (
    'printf "tar %s\\n" "$*" >> "$LOG_FILE"\n'
    'printf partial > "$2"\n'
    'sleep 30 >/dev/null 2>&1 &\n'
    'sleep_pid=$!\n'
    'trap \'kill "$sleep_pid" 2>/dev/null || true; printf "tar_stopped\\n" >> "$LOG_FILE"; exit 143\' TERM\n'
    ': > "$READY_FILE"\n'
    'wait "$sleep_pid"\n'
)


def _write_stub(bin_dir: Path, name: str, body: str) -> None:
    path = bin_dir / name
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


@unittest.skipUnless(os.name == "posix" and BASH, "requires POSIX and Bash")
class LvmSnapshotSignalCleanupTests(unittest.TestCase):
    """Verify HUP/INT/TERM stop tar, clean staged/mount/snapshot, and keep signal status."""

    def _run_and_signal(
        self,
        root: Path,
        sig: signal.Signals,
        *,
        tar_body: str = BLOCKING_TAR,
        blkid_body: str = 'printf "%s\\n" "${BLKID_TYPE:-ext4}"\n',
        overrides: dict[str, str] | None = None,
        pause_at: str | None = None,
        release_continue: bool = False,
    ) -> tuple[int, str, str, list[str]]:
        bin_dir = root / "bin"
        bin_dir.mkdir(exist_ok=True)
        log_file, ready, cont = root / "events.log", root / "ready", root / "continue"
        _write_stub(bin_dir, "date", 'printf "%s\\n" "20261226_120000"\n')
        _write_stub(bin_dir, "blkid", blkid_body)
        _write_stub(bin_dir, "sudo", 'printf "sudo %s\\n" "$*" >> "$LOG_FILE"\nexec "$@"\n')
        _write_stub(bin_dir, "tar", tar_body)
        for name, rc_var in (
            ("lvcreate", "LVCREATE_RC"),
            ("mount", "MOUNT_RC"),
            ("umount", "UMOUNT_RC"),
            ("lvremove", "LVREMOVE_RC"),
        ):
            pause = ""
            if name == pause_at:
                pause = ': > "$READY_FILE"\nwhile [ ! -f "$CONTINUE_FILE" ]; do sleep 0.02; done\n'
            _write_stub(
                bin_dir,
                name,
                f'printf "%s %s\\n" "{name}" "$*" >> "$LOG_FILE"\n'
                + pause
                + f'exit "${{{rc_var}:-0}}"\n',
            )
        env = {
            "HOME": str(root), "PATH": f"{bin_dir}:/usr/bin:/bin",
            "LOG_FILE": str(log_file), "READY_FILE": str(ready), "CONTINUE_FILE": str(cont),
            "SUDO": "", "BACKUP_DIR": str(root / "backups"), "MOUNT_POINT": str(root / "snap"),
            "SNAPSHOT_NAME": "root_snap", "SNAPSHOT_SIZE": "5G",
            "SOURCE_LV": "/dev/aliyun_vg/root", "SNAPSHOT_LV": "/dev/aliyun_vg/root_snap",
            "BLKID_TYPE": "ext4", "LVCREATE_RC": "0", "MOUNT_RC": "0", "UMOUNT_RC": "0", "LVREMOVE_RC": "0",
        }
        if overrides:
            env.update(overrides)
        proc = subprocess.Popen(
            [BASH, str(SCRIPT)], cwd=root, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            deadline = time.monotonic() + 10.0
            while not ready.exists() and time.monotonic() < deadline and proc.poll() is None:
                time.sleep(0.02)
            self.assertTrue(ready.exists(), "stub never reached ready point")
            os.kill(proc.pid, sig)
            if release_continue:
                cont.write_text("go\n", encoding="utf-8")
            stdout, stderr = proc.communicate(timeout=10)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        events = log_file.read_text(encoding="utf-8").splitlines() if log_file.exists() else []
        return proc.returncode, stdout, stderr, events

    def test_interruption_during_snapshot_setup_cleans_only_completed_steps(self) -> None:
        cases = (
            ("lvcreate", {}, ["lvcreate", "lvremove"]),
            ("lvcreate", {"LVCREATE_RC": "5"}, ["lvcreate"]),
            ("mount", {}, ["lvcreate", "mount", "umount", "lvremove"]),
            ("mount", {"MOUNT_RC": "32"}, ["lvcreate", "mount", "lvremove"]),
            ("mount", {"UMOUNT_RC": "32"}, ["lvcreate", "mount", "umount"]),
        )
        for sig, code in ((signal.SIGHUP, 129), (signal.SIGINT, 130), (signal.SIGTERM, 143)):
            for step, overrides, expected in cases:
                with self.subTest(signal=sig.name, step=step, overrides=overrides):
                    with tempfile.TemporaryDirectory() as tmpdir:
                        root = Path(tmpdir)
                        rc, stdout, stderr, events = self._run_and_signal(
                            root,
                            sig,
                            pause_at=step,
                            release_continue=True,
                            overrides=overrides,
                            tar_body='echo tar >> "$LOG_FILE"\nexit 1\n',
                        )
                        self.assertEqual(rc, code, stderr)
                        self.assertEqual(stdout, "")
                        self.assertEqual([line.split()[0] for line in events], expected)
                        if "UMOUNT_RC" in overrides:
                            self.assertIn("umount failed", stderr)
                        self.assertEqual(list((root / "backups").iterdir()), [])

    def test_hup_int_term_stop_tar_before_unmount_and_clean_up(self) -> None:
        for sig, expected_rc in ((signal.SIGHUP, 129), (signal.SIGINT, 130), (signal.SIGTERM, 143)):
            with self.subTest(signal=sig.name), tempfile.TemporaryDirectory() as tmpdir:
                root = Path(tmpdir)
                rc, stdout, stderr, events = self._run_and_signal(root, sig)
                self.assertEqual(rc, expected_rc, stdout + stderr)
                self.assertEqual(stdout, "")
                self.assertEqual(
                    [line.split()[0] for line in events],
                    ["lvcreate", "mount", "tar", "tar_stopped", "umount", "lvremove"],
                    events,
                )
                self.assertEqual(list((root / "backups").iterdir()), [])

    def test_signal_stops_stubborn_tar_and_child_before_cleanup(self) -> None:
        # The child inherits ignored TERM. Keeping its pipe open makes an
        # orphan observable even when the parent exits cooperatively.
        for sudo, parent in (("", "ignore"), ("sudo", "exit")):
            with self.subTest(sudo=sudo, parent=parent), tempfile.TemporaryDirectory() as tmpdir:
                root = Path(tmpdir)
                tar = (
                    "trap '' TERM\n"
                    "sleep 6 &\n"
                    'printf partial > "$2"\n'
                    + ("trap 'exit 143' TERM\n" if parent == "exit" else "")
                    + ': > "$READY_FILE"\nwait\n'
                )
                start = time.monotonic()
                rc, stdout, stderr, events = self._run_and_signal(
                    root, signal.SIGTERM, overrides={"SUDO": sudo}, tar_body=tar
                )
                self.assertLess(time.monotonic() - start, 5, events)
                self.assertEqual(rc, 143, stderr)
                self.assertEqual(stdout, "")
                self.assertEqual(list((root / "backups").iterdir()), [])
                self.assertEqual(
                    [line.split()[0] for line in events if line.startswith(("umount ", "lvremove "))],
                    ["umount", "lvremove"],
                )

    def test_sigterm_preserves_existing_archive_and_removes_staged_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            backups = root / "backups"
            backups.mkdir()
            existing = backups / ARCHIVE
            existing.write_bytes(b"known good archive")
            rc, stdout, stderr, events = self._run_and_signal(root, signal.SIGTERM)
            self.assertEqual(rc, 143, stdout + stderr)
            self.assertEqual(stdout, "")
            self.assertEqual(existing.read_bytes(), b"known good archive")
            self.assertEqual([p.name for p in backups.iterdir()], [ARCHIVE])
            self.assertIn("tar_stopped", events)
            self.assertTrue(any(line.startswith("lvremove -f ") for line in events))

    def test_sigterm_with_sudo_wrapper_stops_tar_and_cleans_up(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            rc, stdout, stderr, events = self._run_and_signal(root, signal.SIGTERM, overrides={"SUDO": "sudo"})
            self.assertEqual(rc, 143, stdout + stderr)
            self.assertEqual(stdout, "")
            self.assertTrue(any(line.startswith("sudo kill -TERM ") for line in events), events)
            self.assertLess(events.index("tar_stopped"), next(i for i, x in enumerate(events) if x.startswith("umount ")))
            self.assertTrue(any(line.startswith("lvremove -f ") for line in events), events)
            self.assertEqual(list((root / "backups").iterdir()), [])

    def test_sigterm_before_mount_removes_snapshot_without_unmount(self) -> None:
        blkid = ': > "$READY_FILE"\nwhile [ ! -f "$CONTINUE_FILE" ]; do sleep 0.02; done\nprintf "ext4\\n"\n'
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            rc, stdout, stderr, events = self._run_and_signal(
                root, signal.SIGTERM, tar_body="exit 0\n", blkid_body=blkid, release_continue=True
            )
            self.assertEqual(rc, 143, stdout + stderr)
            self.assertEqual([line.split()[0] for line in events], ["lvcreate", "lvremove"], events)

    def test_sigterm_reports_cleanup_failures_while_preserving_signal_status(self) -> None:
        cases = (
            ("umount_fails", {"UMOUNT_RC": "32"}, ["lvcreate", "mount", "tar", "tar_stopped", "umount"]),
            ("lvremove_fails", {"LVREMOVE_RC": "5"}, ["lvcreate", "mount", "tar", "tar_stopped", "umount", "lvremove"]),
        )
        for label, overrides, expected_cmds in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmpdir:
                root = Path(tmpdir)
                rc, stdout, stderr, events = self._run_and_signal(root, signal.SIGTERM, overrides=overrides)
                self.assertEqual(rc, 143, stdout + stderr)
                self.assertEqual([line.split()[0] for line in events], expected_cmds, events)
                self.assertIn("/dev/aliyun_vg/root_snap", stderr)
                self.assertEqual(list((root / "backups").iterdir()), [])


if __name__ == "__main__":
    unittest.main()
