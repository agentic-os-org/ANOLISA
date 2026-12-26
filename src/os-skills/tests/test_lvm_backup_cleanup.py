#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Exercise the documented LVM backup in Bash without accessing any volumes."""

from __future__ import annotations

import subprocess
import unittest
from pathlib import Path

DOC = (
    Path(__file__).resolve().parents[1]
    / "system-admin"
    / "backup-restore"
    / "references"
    / "os.md"
)
SNAPSHOT = "/dev/aliyun_vg/root_snap"
MOUNT_DIR = "/mnt/snap"
ALL_STEPS = "lvcreate mount tar umount lvremove"


def lvm_script() -> str:
    text = DOC.read_text(encoding="utf-8")
    section = text.split("## 方法四：LVM 快照（适用于 LVM 环境）\n", 1)[1]
    return section.split("\n## ", 1)[0].split("```bash\n", 1)[1].split("```", 1)[0]


STUBS = r"""
date() { echo 20261226; return "${rc_date:-0}"; }
mountpoint() { return "$MOUNTPOINT_RC"; }
sudo() {
    local rc_var=rc_$1
    case "$1" in
        lvs) if (( $# > 1 )); then rc_var=rc_snap_percent; fi ;;
        vgs|mkdir) ;;
        blkid) printf '%s\n' "$FS_TYPE" ;;
        lvcreate|mount|tar|umount|lvremove) printf '%s\n' "$*" ;;
        *) echo "Unexpected sudo command: $*" >&2; return 99 ;;
    esac
    if [[ $1 == "${INTERRUPT_STAGE:-tar}" && -n $INTERRUPT ]]; then
        kill -s "$INTERRUPT" "$$"
    fi
    return "${!rc_var:-0}"
}
"""


class LvmBackupCleanupTests(unittest.TestCase):
    def check_backup(
        self,
        status: int,
        steps: str,
        *,
        fs_type: str = "xfs",
        mountpoint_rc: int | None = None,
        interrupt: str = "",
        interrupt_stage: str = "tar",
        close_stderr: bool = False,
        **failures: int,
    ) -> subprocess.CompletedProcess[str]:
        script = lvm_script()
        if mountpoint_rc is not None:
            # Exercise an existing directory without creating a real mount point.
            script = script.replace(MOUNT_DIR, ".")
        if close_stderr:
            script = "exec 2>&-\n" + script
        result = subprocess.run(
            ["/bin/bash", "-c", STUBS + script],
            env={
                "PATH": "/nonexistent",
                "FS_TYPE": fs_type,
                "MOUNTPOINT_RC": str(32 if mountpoint_rc is None else mountpoint_rc),
                "INTERRUPT": interrupt,
                "INTERRUPT_STAGE": interrupt_stage,
                **{f"rc_{name}": str(code) for name, code in failures.items()},
            },
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(result.returncode, status, result.stderr)
        calls = [line.split()[0] for line in result.stdout.splitlines()]
        self.assertEqual(calls, steps.split(), result.stderr)
        return result

    def test_success_mounts_read_only_and_releases_in_reverse_order(self) -> None:
        for fs_type, options in (("xfs", "ro,nouuid"), ("ext4", "ro")):
            with self.subTest(fs_type=fs_type):
                result = self.check_backup(0, ALL_STEPS, fs_type=fs_type)
                create, mount, archive, unmount, remove = result.stdout.splitlines()
                self.assertIn("-n root_snap /dev/aliyun_vg/root", create)
                self.assertEqual(mount, f"mount -o {options} {SNAPSHOT} {MOUNT_DIR}")
                self.assertIn("/backups/system/system_snap_20261226.tar.gz", archive)
                self.assertIn(f"-C {MOUNT_DIR} .", archive)
                self.assertEqual(unmount, f"umount {MOUNT_DIR}")
                self.assertEqual(remove, f"lvremove -f {SNAPSHOT}")
                self.assertEqual(result.stderr, "")

    def test_each_failure_returns_its_code_and_releases_owned_resources(self) -> None:
        for stage, status, steps in (
            ("lvcreate", 5, "lvcreate"),
            ("mount", 32, "lvcreate mount lvremove"),
            ("tar", 7, ALL_STEPS),
            ("umount", 16, "lvcreate mount tar umount"),
            ("lvremove", 9, ALL_STEPS),
        ):
            with self.subTest(stage=stage):
                result = self.check_backup(status, steps, **{stage: status})
                if stage in ("umount", "lvremove"):
                    self.assertIn(SNAPSHOT, result.stderr)
                    self.assertIn(stage, result.stderr)
                if stage == "umount":
                    self.assertIn(MOUNT_DIR, result.stderr)

    def test_cleanup_failure_does_not_replace_the_backup_error(self) -> None:
        for first, cleanup, steps in (
            ("tar", "umount", "lvcreate mount tar umount"),
            ("tar", "lvremove", ALL_STEPS),
            ("mount", "lvremove", "lvcreate mount lvremove"),
        ):
            with self.subTest(first=first, cleanup=cleanup):
                result = self.check_backup(7, steps, **{first: 7, cleanup: 9})
                self.assertIn(cleanup, result.stderr)
                self.assertIn(SNAPSHOT, result.stderr)
                self.assertIn("9", result.stderr)

    def test_failed_diagnostic_cannot_replace_the_first_error(self) -> None:
        self.check_backup(7, ALL_STEPS, tar=7, lvremove=9, close_stderr=True)
        self.check_backup(9, ALL_STEPS, lvremove=9, close_stderr=True)
        self.check_backup(2, "lvcreate lvremove", blkid=2, close_stderr=True)

    def test_existing_mount_or_failed_probe_stops_before_creation(self) -> None:
        self.check_backup(1, "", mountpoint_rc=0)
        self.check_backup(4, "", mountpoint_rc=4)
        self.check_backup(0, ALL_STEPS, mountpoint_rc=32)

    def test_volume_checks_stop_at_the_first_failure(self) -> None:
        self.check_backup(6, "", lvs=6)
        self.check_backup(8, "", vgs=8)
        self.check_backup(13, "", mkdir=13)
        self.check_backup(10, "lvcreate lvremove", snap_percent=10)

    def test_failed_or_empty_filesystem_probe_skips_mount(self) -> None:
        self.check_backup(2, "lvcreate lvremove", blkid=2)
        self.check_backup(1, "lvcreate lvremove", fs_type="")

    def test_failed_timestamp_skips_archive_but_cleans_up(self) -> None:
        self.check_backup(11, "lvcreate mount umount lvremove", date=11)

    def test_interruption_during_archive_runs_cleanup_once(self) -> None:
        for signal, status in (("INT", 130), ("TERM", 143), ("HUP", 129)):
            with self.subTest(signal=signal):
                self.check_backup(status, ALL_STEPS, interrupt=signal)

    def test_interruption_during_creation_or_mount_releases_owned_resources(self) -> None:
        for stage, steps in (
            ("lvcreate", "lvcreate lvremove"),
            ("mount", "lvcreate mount umount lvremove"),
        ):
            for signal, status in (("INT", 130), ("TERM", 143), ("HUP", 129)):
                with self.subTest(stage=stage, signal=signal):
                    self.check_backup(
                        status, steps, interrupt=signal, interrupt_stage=stage
                    )

    def test_interrupted_creation_removes_snapshot_when_it_exists(self) -> None:
        self.check_backup(
            130,
            "lvcreate lvremove",
            interrupt="INT",
            interrupt_stage="lvcreate",
            lvcreate=5,
        )

    def test_interrupted_mount_with_unknown_state_keeps_snapshot(self) -> None:
        result = self.check_backup(
            143,
            "lvcreate mount",
            interrupt="TERM",
            interrupt_stage="mount",
            mount=32,
        )
        self.assertIn(SNAPSHOT, result.stderr)
        self.assertIn("unknown", result.stderr)


if __name__ == "__main__":
    unittest.main()
