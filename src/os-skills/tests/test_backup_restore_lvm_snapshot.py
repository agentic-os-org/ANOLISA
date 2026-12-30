# SPDX-License-Identifier: Apache-2.0
"""Regression tests for the backup-restore LVM snapshot helper."""

import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "system-admin/backup-restore/scripts/lvm_snapshot_backup.sh"
BASH = shutil.which("bash")


def _write_stub(bin_dir: Path, name: str, body: str) -> None:
    path = bin_dir / name
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _make_stubs(bin_dir: Path) -> None:
    _write_stub(bin_dir, "date", 'printf "%s\\n" "20261226_120000"\n')
    _write_stub(
        bin_dir,
        "blkid",
        'printf "%s\\n" "${BLKID_TYPE-ext4}"\nexit "${BLKID_RC:-0}"\n',
    )
    _write_stub(bin_dir, "sudo", 'printf "sudo %s\\n" "$*" >> "$LOG_FILE"\nexec "$@"\n')
    for name, rc_var in (
        ("lvcreate", "LVCREATE_RC"),
        ("mount", "MOUNT_RC"),
        ("tar", "TAR_RC"),
        ("umount", "UMOUNT_RC"),
        ("lvremove", "LVREMOVE_RC"),
    ):
        _write_stub(
            bin_dir,
            name,
            f'printf "%s %s\\n" "{name}" "$*" >> "$LOG_FILE"\nexit "${{{rc_var}:-0}}"\n',
        )


@unittest.skipUnless(BASH, "requires Bash")
class BackupRestoreLvmSnapshotTests(unittest.TestCase):
    """Verify snapshot cleanup never hides tar, mount, or umount failures."""

    def _run_script(self, tmpdir: str, args: tuple[str, ...] = (), **overrides: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        root = Path(tmpdir)
        bin_dir = root / "bin"
        bin_dir.mkdir()
        _make_stubs(bin_dir)
        log_file = root / "commands.log"
        env = {
            "HOME": tmpdir,
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "LOG_FILE": str(log_file),
            "SUDO": "",
            "BACKUP_DIR": str(root / "backups"),
            "MOUNT_POINT": str(root / "snap"),
            "SNAPSHOT_NAME": "root_snap",
            "SNAPSHOT_SIZE": "5G",
            "SOURCE_LV": "/dev/aliyun_vg/root",
            "SNAPSHOT_LV": "/dev/aliyun_vg/root_snap",
            "BLKID_TYPE": "xfs",
            "LVCREATE_RC": "0",
            "MOUNT_RC": "0",
            "TAR_RC": "0",
            "UMOUNT_RC": "0",
            "LVREMOVE_RC": "0",
        }
        env.update(overrides)
        result = subprocess.run(
            [BASH, str(SCRIPT), *args],
            cwd=root,
            text=True,
            capture_output=True,
            env=env,
            timeout=15,
            check=False,
        )
        lines = log_file.read_text(encoding="utf-8").splitlines() if log_file.exists() else []
        return result, lines

    def test_success_creates_snapshot_mounts_read_only_and_cleans_up(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            result, lines = self._run_script(tmpdir)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("backups/system_snap_20261226_120000.tar.gz", result.stdout)
            self.assertEqual([line.split()[0] for line in lines], ["lvcreate", "mount", "tar", "umount", "lvremove"])
            self.assertIn("-o ro,nouuid", lines[1])
            self.assertIn("--exclude=", lines[2])
            self.assertIn("-C", lines[2])
            self.assertIn("lvremove -f /dev/aliyun_vg/root_snap", lines[4])

    def test_backup_directory_is_created_with_sudo(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            result, lines = self._run_script(tmpdir, SUDO="sudo")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            backup_dir = Path(tmpdir) / "backups"
            self.assertIn(f"sudo mkdir -p -- {backup_dir}", lines)
            self.assertTrue(backup_dir.is_dir())

    def test_backup_directory_can_start_with_a_dash(self) -> None:
        for backup_dir in ("-backups", "--help", "--"):
            with self.subTest(backup_dir=backup_dir), tempfile.TemporaryDirectory() as tmpdir:
                result, _ = self._run_script(tmpdir, BACKUP_DIR=backup_dir)
                archive = f"{backup_dir}/system_snap_20261226_120000.tar.gz"
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, f"{archive}\n")
                self.assertTrue((Path(tmpdir) / archive).is_file())

    def test_ext4_snapshot_uses_plain_read_only_mount(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            result, lines = self._run_script(tmpdir, BLKID_TYPE="ext4")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("-o ro ", lines[1])
            self.assertNotIn("nouuid", lines[1])

    def test_blkid_failure_stops_before_mount_and_preserves_status(self) -> None:
        cases = (("2", "", "0"), ("8", "xfs", "5"))
        for probe_rc, output, remove_rc in cases:
            with self.subTest(rc=probe_rc), tempfile.TemporaryDirectory() as tmpdir:
                result, lines = self._run_script(
                    tmpdir, BLKID_RC=probe_rc, BLKID_TYPE=output, LVREMOVE_RC=remove_rc
                )
                self.assertEqual(result.returncode, int(probe_rc), result.stderr)
                self.assertIn("blkid", result.stderr)
                self.assertIn("/dev/aliyun_vg/root_snap", result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertEqual(
                    [s.split()[0] for s in lines], ["lvcreate", "lvremove"]
                )
                self.assertEqual(os.listdir(Path(tmpdir) / "backups"), [])
                if remove_rc != "0":
                    self.assertIn("lvremove failed", result.stderr)

    def test_blank_blkid_type_stops_before_mount(self) -> None:
        for output in ("", " \t"):
            with self.subTest(output=output), tempfile.TemporaryDirectory() as tmpdir:
                result, lines = self._run_script(tmpdir, BLKID_TYPE=output)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("blkid", result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertEqual(
                    [s.split()[0] for s in lines], ["lvcreate", "lvremove"]
                )

    def test_tar_failure_preserves_status_and_still_cleans_up(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            result, lines = self._run_script(tmpdir, TAR_RC="7")
            self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
            self.assertNotIn("system_snap_", result.stdout)
            self.assertEqual([line.split()[0] for line in lines], ["lvcreate", "mount", "tar", "umount", "lvremove"])

    def test_umount_failure_keeps_snapshot_and_reports_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            result, lines = self._run_script(tmpdir, UMOUNT_RC="32")
            self.assertEqual(result.returncode, 32, result.stdout + result.stderr)
            self.assertEqual([line.split()[0] for line in lines], ["lvcreate", "mount", "tar", "umount"])
            self.assertIn("/dev/aliyun_vg/root_snap", result.stdout + result.stderr)

    def test_lvremove_failure_is_reported_after_successful_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            result, lines = self._run_script(tmpdir, LVREMOVE_RC="5")
            self.assertEqual(result.returncode, 5, result.stdout + result.stderr)
            self.assertIn("system_snap_20261226_120000.tar.gz", result.stdout)
            self.assertIn("/dev/aliyun_vg/root_snap", result.stdout + result.stderr)
            self.assertEqual([line.split()[0] for line in lines], ["lvcreate", "mount", "tar", "umount", "lvremove"])

    def test_mount_failure_removes_snapshot_without_unmounting(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            result, lines = self._run_script(tmpdir, MOUNT_RC="32")
            self.assertEqual(result.returncode, 32, result.stdout + result.stderr)
            self.assertEqual([line.split()[0] for line in lines], ["lvcreate", "mount", "lvremove"])

    def test_lvcreate_failure_skips_cleanup_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            result, lines = self._run_script(tmpdir, LVCREATE_RC="5")
            self.assertEqual(result.returncode, 5, result.stdout + result.stderr)
            self.assertEqual([line.split()[0] for line in lines], ["lvcreate"])

    def test_inherited_tar_options_stop_before_snapshot_setup(self) -> None:
        for sudo in ("", "sudo"):
            with self.subTest(sudo=sudo), tempfile.TemporaryDirectory() as tmpdir:
                result, lines = self._run_script(tmpdir, SUDO=sudo, TAR_OPTIONS="--no-recursion")
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn("TAR_OPTIONS", result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertEqual(lines, [])
                self.assertFalse((Path(tmpdir) / "backups").exists())

    def test_help_does_not_touch_lvm(self) -> None:
        for flag in ("-h", "--help"):
            with self.subTest(flag=flag), tempfile.TemporaryDirectory() as tmpdir:
                result, lines = self._run_script(tmpdir, (flag,))
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("Usage:", result.stdout)
                self.assertEqual(lines, [])

    def test_invalid_arguments_do_not_start_a_backup(self) -> None:
        for args in (
            ("unexpected",),
            ("",),
            ("", "--help"),
            ("", "--dry-run"),
            ("--help", "extra"),
            ("-h", ""),
        ):
            with self.subTest(args=args), tempfile.TemporaryDirectory() as tmpdir:
                result, lines = self._run_script(tmpdir, args, SUDO="sudo")
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertIn("Error: unexpected argument", result.stderr)
                self.assertIn("Usage:", result.stderr)
                self.assertEqual(lines, [])
                self.assertFalse((Path(tmpdir) / "backups").exists())
                self.assertFalse((Path(tmpdir) / "snap").exists())


if __name__ == "__main__":
    unittest.main()
