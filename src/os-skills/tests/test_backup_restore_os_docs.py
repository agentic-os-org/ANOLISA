#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Run the system backup commands documented by backup-restore against a fake root."""

from __future__ import annotations

import errno
import gzip
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parents[1] / "system-admin/backup-restore"
DOC = SKILL_DIR / "references/os.md"
SCRIPT = SKILL_DIR / "scripts/lvm_snapshot_backup.sh"
TAR_RESTORES = ("从 tar 恢复系统", "方式 A：从 tar 归档恢复系统文件")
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
        self.mount_point = self.root / "snap"
        self._stub("sudo", '"$@"')
        self._stub("mount", 'echo "mount $*" >> "$LOG"; [ -d "${!#}" ]')

    def _stub(self, name: str, body: str) -> None:
        path = self.stubs / name
        path.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
        path.chmod(0o755)

    def _run(self, script: str, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
        env = {"PATH": f"{self.stubs}:{os.environ['PATH']}", "LOG": str(self.log)}
        env.update(extra_env or {})
        return subprocess.run(
            ["bash", "-c", script],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def _mount_step(self, target: Path) -> subprocess.CompletedProcess:
        steps = _block("挂载虚拟文件系统并进入 chroot")
        step = steps[steps.index("# 3. ") : steps.index("# 4. ")]
        return self._run("set -e\n" + step.replace("/mnt/", f"{target}/"))

    def _system_archive(self, source: Path) -> Path:
        script = _block("方法二：tar 全量系统打包")
        script = script.replace("/backups/system", "$SOURCE/backups/system")
        script = re.sub(r"--exclude=('?/)", r'--exclude="$SOURCE"\1', script)
        script, count = re.subn(r"(?m)^    /( \|\||$)", r'    "$SOURCE"\1', script)
        self.assertEqual(count, 1)
        result = self._run(script, {"SOURCE": str(source)})
        self.assertEqual(result.returncode, 0, result.stderr)

        (archive,) = (source / "backups/system").glob("system_*.tar.gz")
        return archive

    def _metadata_archives(self, source: Path) -> dict[Path, Path]:
        """Map each archive to the location of its source tree after extraction."""
        self.mount_point = source
        backup_dir = self.root / "snapshots"
        # Stub LVM and mount operations, but run the script's actual tar command.
        result, _ = self._snapshot_backup("ext4", backup_dir=backup_dir, tar_status=None)
        self.assertEqual(result.returncode, 0, result.stderr)
        (snapshot,) = backup_dir.glob("system_snap_*.tar.gz")
        # The snapshot archives "." from the mount point. Method 2 archives an absolute path.
        return {snapshot: Path("."), self._system_archive(source): source.relative_to("/")}

    def _restore_system_tar(self, archive: Path, heading: str) -> Path:
        target = self.root / f"{archive.stem}-{heading}"
        target.mkdir()
        self._stub("mountpoint", 'test -d "${!#}"')
        script = _block(heading)
        script, count = re.subn(r'(?m)^    BACKUP=".*"$', '    BACKUP="$ARCHIVE"', script)
        self.assertEqual(count, 1)
        script = script.replace('"/mnt/newroot"', '"$DEST"').replace(" /mnt ", ' "$DEST" ')
        self.assertNotRegex(script, r'-C /|"/mnt|/backups/')
        result = self._run(script, {"ARCHIVE": str(archive), "DEST": str(target)})
        self.assertEqual(result.returncode, 0, result.stderr)
        return target

    @unittest.skipUnless(_is_gnu_tar() and hasattr(os, "setxattr"), "requires GNU tar and xattrs")
    def test_system_tar_restores_user_attributes(self) -> None:
        source = self.root / "source"
        source.mkdir()
        (source / "report").write_bytes(b"ready")
        try:
            os.setxattr(source / "report", "user.report", b"v1\x00\xff")
        except OSError as exc:
            if exc.errno == errno.ENOTSUP:
                self.skipTest("filesystem lacks user xattrs")
            raise
        for archive, prefix in self._metadata_archives(source).items():
            for heading in TAR_RESTORES:
                with self.subTest(archive=archive.name, heading=heading):
                    restored = self._restore_system_tar(archive, heading) / prefix
                    self.assertEqual(os.getxattr(restored / "report", "user.report"), b"v1\x00\xff")

    @unittest.skipUnless(_is_gnu_tar() and shutil.which("setfacl"), "requires GNU tar and setfacl")
    def test_system_tar_restores_inheritance_for_new_files(self) -> None:
        source = self.root / "source"
        (source / "reports").mkdir(parents=True)
        acl = subprocess.run(
            ["setfacl", "-m", "d:u::rwx,d:g::r-x,d:o::---", source / "reports"],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
            env={**os.environ, "LC_ALL": "C"},
        )
        if "Operation not supported" in acl.stderr:
            self.skipTest("filesystem lacks ACL support")
        self.assertEqual(acl.returncode, 0, acl.stderr)
        for archive, prefix in self._metadata_archives(source).items():
            for heading in TAR_RESTORES:
                with self.subTest(archive=archive.name, heading=heading):
                    restored = self._restore_system_tar(archive, heading) / prefix
                    report = restored / "reports/new"
                    result = self._run('umask 022; touch "$REPORT"', {"REPORT": str(report)})
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(report.stat().st_mode & 0o777, 0o640)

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

        restored = self._restore_system_tar(self._system_archive(source), "从 tar 恢复系统") / source.relative_to("/")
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

    def test_restic_restore_uses_one_selected_snapshot_and_destination(self) -> None:
        self._stub("restic", 'echo "$*" >> "$LOG"')
        self._stub("mountpoint", 'test "$*" = "-q /mnt"')
        script = _block("从 restic 恢复")
        for scope, expected in (
            ("system", "--target /mnt/restore"),
            ("etc", "--include /etc --target /tmp/etc-restore"),
            ("bare-metal", "--target /mnt"),
        ):
            with self.subTest(scope=scope):
                self.log.write_text("")
                env = {"RESTORE_ID": "ab12cd34", "RESTORE_SCOPE": scope}
                result = self._run(script, env)
                self.assertEqual(result.returncode, 0, result.stderr)
                calls = self.log.read_text().splitlines()
                self.assertEqual(len(calls), 1)
                self.assertTrue(calls[0].endswith(f" restore ab12cd34 {expected}"), calls)
        self.assertNotIn("restore latest", DOC.read_text(encoding="utf-8"))

    def test_restic_restore_requires_explicit_id_scope_and_bare_metal_mount(self) -> None:
        self._stub("restic", 'echo "$*" >> "$LOG"')
        self._stub("mountpoint", "exit 1")
        script = _block("从 restic 恢复")
        for snapshot, scope in (
            ("", "etc"),
            ("latest", "system"),
            ("abcdef0", "system"),
            ("a" * 65, "system"),
            ("ab12cd34:/etc", "system"),
            ("ab12cd34", ""),
            ("ab12cd34", "other"),
            ("ab12cd34", "bare-metal"),
        ):
            with self.subTest(snapshot=snapshot, scope=scope):
                result = self._run(script, {"RESTORE_ID": snapshot, "RESTORE_SCOPE": scope})
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.log.read_text(), "")

    def test_restic_restore_preserves_snapshot_lookup_failure(self) -> None:
        self._stub("restic", "exit 10")
        env = {"RESTORE_ID": "f" * 64, "RESTORE_SCOPE": "system"}
        self.assertEqual(self._run(_block("从 restic 恢复"), env).returncode, 10)

    def test_restic_retention_targets_the_matching_system_backup(self) -> None:
        self._stub("restic", 'echo "$*" >> "$LOG"')
        for tag, script in (
            ("full-system", _block("备份整个系统") + "\n" + _block("快照清理策略")),
            ("scheduled", _block("自动化系统备份脚本")),
        ):
            with self.subTest(tag=tag):
                self.log.write_text("")
                result = self._run(script, {"RESTIC_HOST": "backup-node"})
                self.assertEqual(result.returncode, 0, result.stderr)
                calls = self.log.read_text().splitlines()
                (backup,) = [line.split() for line in calls if "backup" in line.split()]
                (forget,) = [line.split() for line in calls if "forget" in line.split()]
                self.assertEqual(backup[backup.index("backup") + 1], "/")
                for args in (backup, forget):
                    self.assertIn("--tag", args)
                    self.assertEqual(args[args.index("--tag") + 1], tag)
                    self.assertIn("--host", args)
                    self.assertEqual(args[args.index("--host") + 1], "backup-node")
                self.assertIn("--path", forget)
                self.assertEqual(forget[forget.index("--path") + 1], "/")
                self.assertEqual("--dry-run" in forget, tag == "full-system")

    def test_scheduled_backup_stops_if_host_is_empty(self) -> None:
        self._stub("uname", "exit 0")
        self._stub("restic", 'echo "$*" >> "$LOG"')
        result = self._run(_block("自动化系统备份脚本"))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.log.read_text(), "")

    def _run_image(self, *, restore=False, confirm="YES") -> subprocess.CompletedProcess:
        self._stub("lsblk", "exit 0")
        self._stub("fdisk", "exit 0")
        self._stub("date", "echo 20240315")
        block = _block("dd 恢复" if restore else "方法三：dd 磁盘镜像")
        # Use real dd and gzip, confined to regular files in the fixture.
        block = block.replace("/dev/vda", "./source").replace("/dev/vdb", "./target")
        block = block.replace("/backups/", "./")
        self.assertNotIn("/dev/", block)
        return self._run('cd "${LOG%/*}" || exit 1\n' + f"exec <<< {confirm}\n" + block)

    def test_failed_image_read_keeps_previous_backup(self) -> None:
        image = self.root / "disk_vda_20240315.img.gz"
        previous = gzip.compress(b"last good backup")
        for source in ("missing", "empty"):
            with self.subTest(source=source):
                if source == "empty":
                    (self.root / "source").touch()
                image.write_bytes(previous)
                result = self._run_image()
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(image.read_bytes(), previous)
                self.assertEqual(list(self.root.glob(image.name + ".*")), [])

    def test_bad_image_does_not_open_restore_target(self) -> None:
        target = self.root / "target"
        for data in (gzip.compress(b"partial")[:-4], gzip.compress(b"")):
            with self.subTest(size=len(data)):
                target.write_bytes(b"keep")
                (self.root / "disk_vda_20240315.img.gz").write_bytes(data)
                result = self._run_image(restore=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(target.read_bytes(), b"keep")

    def test_disk_image_round_trip_requires_confirmation(self) -> None:
        data = bytes(range(256)) * 100
        (self.root / "source").write_bytes(data)
        result = self._run_image()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(str(len(data)), result.stdout)
        self.assertEqual(self._run_image(restore=True, confirm="NO").returncode, 0)
        self.assertFalse((self.root / "target").exists())
        restored = self._run_image(restore=True)
        self.assertEqual(restored.returncode, 0, restored.stderr)
        self.assertEqual((self.root / "target").read_bytes(), data)

    def _snapshot_backup(
        self,
        fs_type: str,
        mount_status: int = 0,
        *,
        tar_status: int | None = 0,
        umount_status: int = 0,
        lvremove_status: int = 0,
        backup_dir: Path | None = None,
    ) -> tuple[subprocess.CompletedProcess, list[str]]:
        self.log.write_text("", encoding="utf-8")
        for name in ("lvs", "vgs", "lvcreate"):
            self._stub(name, "exit 0")
        self._stub("blkid", f"echo {fs_type}")
        self._stub("mount", f'echo "mount $*" >> "$LOG"; exit {mount_status}')
        self._stub("umount", f'echo "umount $*" >> "$LOG"; exit {umount_status}')
        self._stub("lvremove", f'echo "lvremove $*" >> "$LOG"; exit {lvremove_status}')
        if tar_status is not None:
            self._stub("tar", f'echo "tar" >> "$LOG"; exit {tar_status}')
        script = _block("方法四：LVM 快照（适用于 LVM 环境）").replace(
            "scripts/lvm_snapshot_backup.sh", SCRIPT.as_posix()
        )
        proc = self._run(
            script,
            {
                "BACKUP_DIR": str(backup_dir or (self.root / "backups/system")),
                "MOUNT_POINT": str(self.mount_point),
                "SNAPSHOT_NAME": "root_snap",
                "SNAPSHOT_SIZE": "5G",
                "SOURCE_LV": "/dev/aliyun_vg/root",
                "SNAPSHOT_LV": "/dev/aliyun_vg/root_snap",
            },
        )
        return proc, self.log.read_text(encoding="utf-8").splitlines()

    def test_snapshot_uses_nouuid_only_for_xfs(self) -> None:
        for fs_type, options in (("xfs", "ro,nouuid"), ("ext4", "ro")):
            with self.subTest(fs_type=fs_type):
                backup_dir = self.root / "backups" / fs_type / "system"
                proc, lines = self._snapshot_backup(fs_type, backup_dir=backup_dir)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(
                    lines,
                    [
                        f"mount -o {options} -- /dev/aliyun_vg/root_snap {self.mount_point}",
                        "tar",
                        f"umount -- {self.mount_point}",
                        "lvremove -f /dev/aliyun_vg/root_snap",
                    ],
                )

    def test_failed_snapshot_mount_does_not_create_an_empty_backup(self) -> None:
        proc, lines = self._snapshot_backup("xfs", mount_status=32)
        self.assertEqual(proc.returncode, 32, proc.stderr)
        self.assertNotIn("tar", lines)
        self.assertIn("lvremove -f /dev/aliyun_vg/root_snap", lines)

    def test_snapshot_tar_failure_keeps_exit_code_and_cleans_up(self) -> None:
        proc, lines = self._snapshot_backup("ext4", tar_status=7)
        self.assertEqual(proc.returncode, 7, proc.stderr)
        self.assertIn(f"umount -- {self.mount_point}", lines)
        self.assertIn("lvremove -f /dev/aliyun_vg/root_snap", lines)

    def test_snapshot_umount_failure_keeps_snapshot_and_reports_path(self) -> None:
        proc, lines = self._snapshot_backup("ext4", umount_status=32)
        self.assertEqual(proc.returncode, 32, proc.stderr)
        self.assertIn(f"umount -- {self.mount_point}", lines)
        self.assertNotIn("lvremove -f /dev/aliyun_vg/root_snap", lines)
        self.assertIn("/dev/aliyun_vg/root_snap", proc.stdout + proc.stderr)

    def test_snapshot_lvremove_failure_reports_snapshot_path(self) -> None:
        proc, lines = self._snapshot_backup("ext4", lvremove_status=5)
        self.assertEqual(proc.returncode, 5, proc.stderr)
        self.assertIn("lvremove -f /dev/aliyun_vg/root_snap", lines)
        self.assertIn("/dev/aliyun_vg/root_snap", proc.stdout + proc.stderr)

    @unittest.skipUnless(os.name == "posix", "requires POSIX signals")
    def test_snapshot_sigterm_cleans_up_mount_and_snapshot(self) -> None:
        self.log.write_text("", encoding="utf-8")
        ready = self.root / "tar_ready"
        for name in ("lvs", "vgs", "lvcreate"):
            self._stub(name, "exit 0")
        self._stub("sudo", 'exec "$@"')
        self._stub("blkid", "echo ext4")
        self._stub("umount", 'echo "umount $*" >> "$LOG"; exit 0')
        self._stub("lvremove", 'echo "lvremove $*" >> "$LOG"; exit 0')
        self._stub("tar", 'printf partial > "$2"\nprintf "%s\n" "$PPID" > "$READY.tmp"\nmv "$READY.tmp" "$READY"\nexec sleep 30')
        script = _block("方法四：LVM 快照（适用于 LVM 环境）").replace("scripts/lvm_snapshot_backup.sh", SCRIPT.as_posix())
        env = {
            "PATH": f"{self.stubs}:{os.environ['PATH']}", "LOG": str(self.log), "READY": str(ready),
            "BACKUP_DIR": str(self.root / "backups/system"), "MOUNT_POINT": str(self.mount_point),
            "SNAPSHOT_NAME": "root_snap", "SNAPSHOT_SIZE": "5G",
            "SOURCE_LV": "/dev/aliyun_vg/root", "SNAPSHOT_LV": "/dev/aliyun_vg/root_snap",
        }
        proc = subprocess.Popen(
            ["bash", "-c", script], env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            deadline = time.monotonic() + 10
            while not ready.exists() and time.monotonic() < deadline and proc.poll() is None:
                time.sleep(0.02)
            self.assertTrue(ready.exists(), "tar stub did not start")
            os.kill(int(ready.read_text(encoding="utf-8").strip()), signal.SIGTERM)
            stdout, stderr = proc.communicate(timeout=10)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        self.assertEqual(proc.returncode, 143, stdout + stderr)
        lines = self.log.read_text(encoding="utf-8").splitlines()
        self.assertIn(f"umount -- {self.mount_point}", lines)
        self.assertIn("lvremove -f /dev/aliyun_vg/root_snap", lines)
        self.assertEqual(list((self.root / "backups/system").iterdir()), [])


if __name__ == "__main__":
    unittest.main()
