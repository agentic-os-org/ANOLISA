# SPDX-License-Identifier: Apache-2.0
"""Verify LVM snapshot backups publish only complete, private archives."""

from __future__ import annotations

import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "system-admin/backup-restore/scripts/lvm_snapshot_backup.sh"
)
BASH = shutil.which("bash")
TAR = shutil.which("tar")
ARCHIVE = "system_snap_20261226_120000.tar.gz"


def _write_stub(bin_dir: Path, name: str, body: str) -> None:
    path = bin_dir / name
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


@unittest.skipUnless(BASH and TAR, "requires Bash and tar")
class LvmSnapshotPublishTests(unittest.TestCase):
    def _run(
        self,
        root: Path,
        *,
        tar_body: str | None = None,
        stubs: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        bin_dir = root / "bin"
        bin_dir.mkdir(exist_ok=True)
        _write_stub(bin_dir, "date", 'printf "%s\\n" "20261226_120000"\n')
        _write_stub(bin_dir, "blkid", 'printf "%s\\n" "ext4"\n')
        for name in ("lvcreate", "mount", "umount", "lvremove"):
            _write_stub(bin_dir, name, "exit 0\n")
        if tar_body is not None:
            _write_stub(bin_dir, "tar", tar_body)
        for name, body in (stubs or {}).items():
            _write_stub(bin_dir, name, body)
        env = {
            "HOME": str(root),
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "SUDO": "",
            "BACKUP_DIR": str(root / "backups"),
            "MOUNT_POINT": str(root / "snap"),
            "SNAPSHOT_NAME": "root_snap",
            "SNAPSHOT_SIZE": "5G",
            "SOURCE_LV": "/dev/aliyun_vg/root",
            "SNAPSHOT_LV": "/dev/aliyun_vg/root_snap",
        }
        return subprocess.run(
            [BASH, str(SCRIPT)],
            cwd=root,
            text=True,
            capture_output=True,
            env=env,
            timeout=30,
            check=False,
        )

    def _backup_entries(self, root: Path) -> list[str]:
        backups = root / "backups"
        return sorted(p.name for p in backups.iterdir()) if backups.is_dir() else []

    def test_tar_failure_publishes_nothing_and_removes_the_staged_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            result = self._run(root, tar_body='printf partial > "$2"\nexit 7\n')
            self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
            self.assertNotIn("system_snap_", result.stdout)
            self.assertEqual(self._backup_entries(root), [])

    def test_tar_failure_keeps_an_existing_archive_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            backups = root / "backups"
            backups.mkdir()
            existing = backups / ARCHIVE
            existing.write_bytes(b"previous complete backup")
            result = self._run(root, tar_body='printf partial > "$2"\nexit 7\n')
            self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
            self.assertEqual(existing.read_bytes(), b"previous complete backup")
            self.assertEqual(self._backup_entries(root), [ARCHIVE])

    def test_success_keeps_an_existing_archive_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            backups = root / "backups"
            backups.mkdir()
            existing = backups / ARCHIVE
            existing.write_bytes(b"previous complete backup")
            result = self._run(root)
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(existing.read_bytes(), b"previous complete backup")
            self.assertEqual(self._backup_entries(root), [ARCHIVE])

    def test_publish_failure_removes_the_staged_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            result = self._run(root, stubs={"ln": "exit 9\n"})
            self.assertEqual(result.returncode, 9, result.stdout + result.stderr)
            self.assertEqual(self._backup_entries(root), [])

    def test_success_publishes_a_private_archive_without_virtual_contents(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            snap = root / "snap"
            for name in ("etc", "proc", "sys"):
                (snap / name).mkdir(parents=True)
            (snap / "etc/kept").write_text("keep", encoding="utf-8")
            (snap / "proc/volatile").write_text("skip", encoding="utf-8")
            (snap / "sys/volatile").write_text("skip", encoding="utf-8")
            result = self._run(root)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            archive = root / "backups" / ARCHIVE
            self.assertIn(str(archive), result.stdout)
            self.assertEqual(self._backup_entries(root), [ARCHIVE])
            self.assertEqual(stat.S_IMODE(archive.stat().st_mode), 0o600)
            with tarfile.open(archive) as package:
                names = {member.name.removeprefix("./") for member in package.getmembers()}
            self.assertIn("etc/kept", names)
            self.assertIn("proc", names)
            self.assertIn("sys", names)
            self.assertNotIn("proc/volatile", names)
            self.assertNotIn("sys/volatile", names)


if __name__ == "__main__":
    unittest.main()
