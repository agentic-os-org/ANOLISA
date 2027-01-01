# SPDX-License-Identifier: Apache-2.0
"""Regression tests for LVM snapshot path derivation and tar excludes."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "system-admin/backup-restore/scripts/lvm_snapshot_backup.sh"
BASH = shutil.which("bash")


def _is_gnu_tar() -> bool:
    if not shutil.which("tar"):
        return False
    proc = subprocess.run(["tar", "--version"], capture_output=True, text=True, check=False)
    return "GNU tar" in proc.stdout


def _write_stub(bin_dir: Path, name: str, body: str) -> None:
    path = bin_dir / name
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _make_stubs(bin_dir: Path, *, stub_tar: bool = True) -> None:
    _write_stub(bin_dir, "date", 'printf "%s\\n" "20261227_120000"\n')
    _write_stub(
        bin_dir,
        "blkid",
        'printf "blkid %s\\n" "$*" >> "$LOG_FILE"\n'
        'printf "%s\\n" "${BLKID_TYPE:-ext4}"\n',
    )
    commands = [
        ("lvcreate", "LVCREATE_RC"),
        ("mount", "MOUNT_RC"),
        ("umount", "UMOUNT_RC"),
        ("lvremove", "LVREMOVE_RC"),
    ]
    if stub_tar:
        commands.append(("tar", "TAR_RC"))
    for name, rc_var in commands:
        _write_stub(
            bin_dir,
            name,
            f'printf "%s %s\\n" "{name}" "$*" >> "$LOG_FILE"\nexit "${{{rc_var}:-0}}"\n',
        )


@unittest.skipUnless(BASH, "requires Bash")
class BackupRestoreLvmSnapshotPathTests(unittest.TestCase):
    """Verify SNAPSHOT_LV derivation and real tar /proc /sys exclusions."""

    def _run_script(
        self,
        root: Path,
        *,
        args: tuple[str, ...] = (),
        stub_tar: bool = True,
        env_overrides: dict[str, str] | None = None,
    ) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        bin_dir = root / "bin"
        bin_dir.mkdir(exist_ok=True)
        _make_stubs(bin_dir, stub_tar=stub_tar)
        log_file = root / "commands.log"
        if log_file.exists():
            log_file.unlink()
        env = {
            "HOME": str(root),
            "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "LOG_FILE": str(log_file),
            "SUDO": "",
            "BACKUP_DIR": str(root / "backups"),
            "MOUNT_POINT": str(root / "snap"),
            "SNAPSHOT_SIZE": "5G",
            "BLKID_TYPE": "ext4",
        }
        if env_overrides:
            env.update(env_overrides)
        result = subprocess.run(
            [BASH, str(SCRIPT), *args],
            cwd=root,
            text=True,
            capture_output=True,
            env=env,
            timeout=20,
            check=False,
        )
        lines = log_file.read_text(encoding="utf-8").splitlines() if log_file.exists() else []
        return result, lines

    def test_derives_snapshot_lv_when_unset(self) -> None:
        cases = (
            ("default-aliyun-vg", {}, "/dev/aliyun_vg/root_snap"),
            ("custom-dev-vg-lv", {"SOURCE_LV": "/dev/vg0/root"}, "/dev/vg0/root_snap"),
            ("shorthand-vg-lv", {"SOURCE_LV": "vg0/root"}, "/dev/vg0/root_snap"),
            (
                "mapper-escaped-hyphens",
                {"SOURCE_LV": "/dev/mapper/ubuntu--vg-ubuntu--lv", "SNAPSHOT_NAME": "root-snap"},
                "/dev/mapper/ubuntu--vg-root--snap",
            ),
            (
                "explicit-snapshot-lv-override",
                {"SOURCE_LV": "/dev/vg0/root", "SNAPSHOT_LV": "/dev/custom_vg/my_snap"},
                "/dev/custom_vg/my_snap",
            ),
        )
        for label, overrides, expected_snap in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmpdir:
                root = Path(tmpdir)
                result, lines = self._run_script(root, env_overrides=overrides)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(f"blkid -o value -s TYPE {expected_snap}", lines)
                self.assertIn(f"mount -o ro -- {expected_snap} {root / 'snap'}", lines)
                self.assertIn(f"lvremove -f {expected_snap}", lines)

    def test_mount_failure_cleans_up_derived_snapshot_on_custom_vg(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            result, lines = self._run_script(
                root,
                env_overrides={"SOURCE_LV": "/dev/vg0/root", "MOUNT_RC": "32"},
            )
            self.assertEqual(result.returncode, 32, result.stdout + result.stderr)
            self.assertIn("lvremove -f /dev/vg0/root_snap", lines)
            self.assertFalse(any("aliyun_vg" in line for line in lines), lines)

    def test_rejects_unrecognized_source_lv_before_lvcreate(self) -> None:
        invalid_sources = (
            "/dev/sda1",
            "/dev/mapper/plain",
            "/dev/mapper/a-b-c",
            "/dev/mapper/-lv",
            "/dev/mapper/vg-",
            "/dev/disk/by-uuid/abc",
            "/dev/../root",
            "/tmp/vg0/root",
        )
        for source_lv in invalid_sources:
            with self.subTest(source_lv=source_lv), tempfile.TemporaryDirectory() as tmpdir:
                root = Path(tmpdir)
                result, lines = self._run_script(root, env_overrides={"SOURCE_LV": source_lv})
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertEqual(lines, [], f"commands ran before validation: {lines}")
                self.assertIn("SNAPSHOT_LV", result.stderr)

    def test_help_and_sourcing_succeed_with_unrecognized_source_lv(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            result, lines = self._run_script(
                root,
                args=("--help",),
                env_overrides={"SOURCE_LV": "/dev/sda1"},
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("Usage:", result.stdout)
            self.assertEqual(lines, [])

            sourced = subprocess.run(
                [BASH, "-c", f'source "{SCRIPT}"'],
                env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "SOURCE_LV": "/dev/sda1"},
                text=True,
                capture_output=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(sourced.returncode, 0, sourced.stdout + sourced.stderr)

    @unittest.skipUnless(_is_gnu_tar(), "requires GNU tar")
    def test_dash_prefixed_mount_points_are_used_through_cleanup(self) -> None:
        for point in ("-snap", "--help", "--"):
            with self.subTest(point=point), tempfile.TemporaryDirectory() as tmpdir:
                root = Path(tmpdir)
                result, lines = self._run_script(
                    root, stub_tar=False, env_overrides={"MOUNT_POINT": point}
                )

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue((root / point).is_dir())
                self.assertIn(f"mount -o ro -- /dev/aliyun_vg/root_snap {point}", lines)
                self.assertIn(f"umount -- {point}", lines)
                self.assertEqual(lines[-1], "lvremove -f /dev/aliyun_vg/root_snap")
                archive = root / "backups/system_snap_20261227_120000.tar.gz"
                self.assertEqual(result.stdout, f"{archive}\n")
                # The stub mount leaves the newly created directory empty.
                with tarfile.open(archive, "r:gz") as package:
                    self.assertEqual(package.getnames(), ["."])

    @unittest.skipUnless(_is_gnu_tar(), "requires GNU tar")
    def test_real_tar_excludes_proc_and_sys_contents_but_keeps_mount_points(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            snap = root / "snap"
            files = {
                "proc/1/status": "Name:\tinit\n",
                "proc/.hidden": "secret\n",
                "sys/class/net/lo": "up\n",
                "sys/.hidden": "kernel\n",
                "etc/fstab": "/dev/vg0/root / ext4 defaults 1 1\n",
                "etc/proc/kept": "nested-proc-data\n",
                "var/sys/kept": "nested-sys-data\n",
            }
            for rel, content in files.items():
                path = snap / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")

            result, _ = self._run_script(root, stub_tar=False)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

            archive_path = Path(result.stdout.strip().splitlines()[-1])
            self.assertTrue(archive_path.is_file(), result.stdout)
            with tarfile.open(archive_path, "r:gz") as tf:
                names = {member.name.rstrip("/") for member in tf.getmembers()}
                self.assertIn("./proc", names)
                self.assertIn("./sys", names)
                self.assertIn("./etc/fstab", names)
                self.assertIn("./etc/proc/kept", names)
                self.assertIn("./var/sys/kept", names)
                for excluded in (
                    "./proc/1",
                    "./proc/1/status",
                    "./proc/.hidden",
                    "./sys/class",
                    "./sys/class/net/lo",
                    "./sys/.hidden",
                ):
                    self.assertNotIn(excluded, names)


if __name__ == "__main__":
    unittest.main()
