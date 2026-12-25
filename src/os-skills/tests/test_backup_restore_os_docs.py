#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Run the system backup commands documented by backup-restore against a fake root."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

DOC = (
    Path(__file__).resolve().parents[1]
    / "system-admin/backup-restore/references/os.md"
)
VIRTUAL = ("proc", "sys", "dev", "run", "tmp", "mnt", "media")


def _block(heading: str) -> str:
    """Return the first bash block below the ``## heading`` or ``### heading`` line."""
    text = DOC.read_text(encoding="utf-8")
    section = re.split(rf"\n###? {re.escape(heading)}\n", text, maxsplit=1)[1]
    return re.search(r"```bash\n(.*?)```", section, re.S).group(1)


def _is_gnu_tar() -> bool:
    if not shutil.which("tar"):
        return False
    result = subprocess.run(["tar", "--version"], capture_output=True, text=True)
    return "GNU tar" in result.stdout


@unittest.skipUnless(shutil.which("bash"), "bash not available")
class BackupRestoreOsDocsTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.stubs = self.root / "stubs"
        self.stubs.mkdir()
        self.log = self.root / "log"
        self.log.touch()
        self._stub("sudo", '"$@"')
        self._stub("mount", 'echo "mount $*" >> "$LOG"; [ -d "${!#}" ]')

    def _stub(self, name: str, body: str) -> None:
        path = self.stubs / name
        path.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
        path.chmod(0o755)

    def _run(self, script: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", "-c", script],
            env={"PATH": f"{self.stubs}:{os.environ['PATH']}", "LOG": str(self.log)},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def _mount_step(self, target: Path) -> subprocess.CompletedProcess:
        steps = _block("裸机恢复完整流程")
        step = steps[steps.index("# 3. ") : steps.index("# 4. ")]
        return self._run("set -e\n" + step.replace("/mnt/", f"{target}/"))

    @unittest.skipUnless(_is_gnu_tar(), "the documented command needs GNU tar")
    def test_tar_backup_keeps_mount_points_without_their_contents(self) -> None:
        source = self.root / "source"
        for name in VIRTUAL:
            (source / name).mkdir(parents=True)
            (source / name / "volatile").write_text("skip", encoding="utf-8")
        (source / "tmp").chmod(0o1777)
        for name in ("etc/proc/kept", "var/tmp/kept", "srv/run/kept"):
            (source / name).parent.mkdir(parents=True)
            (source / name).write_text("keep", encoding="utf-8")

        script = _block("方法二：tar 全量系统打包")
        script = script.replace("/backups/system", str(source / "backups/system"))
        script = re.sub(r"(--exclude='?)/", rf"\g<1>{source}/", script)
        script, count = re.subn(r"(?m)^    /$", f"    {source}", script)
        self.assertEqual(count, 1)
        result = self._run(script)
        self.assertEqual(result.returncode, 0, result.stderr)

        restored = self.root / "restored"
        restored.mkdir()
        (archive,) = (source / "backups/system").glob("system_*.tar.gz")
        subprocess.run(["tar", "-xzpf", archive, "-C", restored], check=True)
        restored /= source.relative_to("/")
        for name in VIRTUAL:
            with self.subTest(name=name):
                self.assertTrue((restored / name).is_dir())
                self.assertEqual(list((restored / name).iterdir()), [])
        self.assertEqual((restored / "tmp").stat().st_mode & 0o7777, 0o1777)
        for name in ("etc/proc/kept", "var/tmp/kept", "srv/run/kept"):
            self.assertTrue((restored / name).is_file(), name)
        self.assertFalse((restored / "backups/system").exists())

        mounted = self._mount_step(restored)
        self.assertEqual(mounted.returncode, 0, mounted.stderr)

    def test_bare_metal_restore_accepts_backups_without_mount_points(self) -> None:
        target = self.root / "old-backup"
        (target / "etc").mkdir(parents=True)
        result = self._mount_step(target)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.log.read_text(encoding="utf-8").splitlines(),
            [f"mount --bind /{n} {target}/{n}" for n in ("proc", "sys", "dev", "run")],
        )
        self.assertEqual((target / "tmp").stat().st_mode & 0o7777, 0o1777)

    def test_every_full_backup_excludes_contents_not_mount_points(self) -> None:
        for heading in ("备份整个系统", "方法二：tar 全量系统打包", "自动化系统备份脚本"):
            excludes = re.findall(r"--exclude=(\S+)", _block(heading))
            for name in VIRTUAL:
                with self.subTest(heading=heading, name=name):
                    self.assertIn(f"'/{name}/*'", excludes)
                    self.assertNotIn(f"/{name}", excludes)

    def _snapshot_backup(self, fs_type: str, mount_status: int = 0) -> list[str]:
        self.log.write_text("", encoding="utf-8")
        for name in ("lvs", "vgs", "lvcreate", "umount", "lvremove", "mkdir"):
            self._stub(name, "exit 0")
        self._stub("blkid", f"echo {fs_type}")
        self._stub("mount", f'echo "mount $*" >> "$LOG"; exit {mount_status}')
        self._stub("tar", 'echo "tar" >> "$LOG"')
        self._run(_block("方法四：LVM 快照（适用于 LVM 环境）"))
        return self.log.read_text(encoding="utf-8").splitlines()

    def test_snapshot_uses_nouuid_only_for_xfs(self) -> None:
        for fs_type, options in (("xfs", "ro,nouuid"), ("ext4", "ro")):
            with self.subTest(fs_type=fs_type):
                self.assertEqual(
                    self._snapshot_backup(fs_type),
                    [f"mount -o {options} /dev/aliyun_vg/root_snap /mnt/snap", "tar"],
                )

    def test_failed_snapshot_mount_does_not_create_an_empty_backup(self) -> None:
        self.assertNotIn("tar", self._snapshot_backup("xfs", mount_status=32))


if __name__ == "__main__":
    unittest.main()
