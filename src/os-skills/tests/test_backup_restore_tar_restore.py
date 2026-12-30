# SPDX-License-Identifier: Apache-2.0
"""Run the documented tar restores in a temporary root, with good and damaged archives."""

import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

REFERENCES = Path(__file__).resolve().parents[1] / "system-admin/backup-restore/references"
WORKSPACE = ("workspace.md", "### 从 tar 归档恢复", 0)
HOME_STAGE = ("user.md", "### 从完整家目录归档恢复", 0)
HOME_FINAL = ("user.md", "### 从完整家目录归档恢复", 1)
DOTFILES = ("user.md", "### 从 dotfiles 备份恢复", 0)
SYSTEM = ("os.md", "### 从 tar 恢复系统", 0)
BARE_METAL = ("os.md", "### 方式 A：从 tar 归档恢复系统文件", 0)
# Where each archive is unpacked, and whether the example first unpacks to a new directory.
EXAMPLES = {
    WORKSPACE: ("restore", True),
    HOME_STAGE: ("backups/restore", True),
    HOME_FINAL: (".", False),
    DOTFILES: ("home/alice", False),
    SYSTEM: ("mnt/newroot", False),
    BARE_METAL: ("mnt", False),
}
MEMBER = {DOTFILES: ".bashrc"}


@unittest.skipUnless(shutil.which("bash") and shutil.which("tar"), "needs bash and tar")
class TarRestoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="tar restore ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.stubs = self.root / "stubs"
        self.stubs.mkdir()
        self.stub("sudo", 'exec "$@"')
        self.stub("mountpoint", 'exit "${MOUNT_RC:-0}"')
        # The first $EXTRACT_OK extractions work, the next one stops halfway.
        self.stub("tar", f"""real={shutil.which("tar")}
case "$1" in -x*)
    n=$(cat "$COUNT" 2>/dev/null || echo 0); echo $((n + 1)) > "$COUNT"
    if [ "$n" -ge "${{EXTRACT_OK:-9}}" ]; then "$real" "$@"; exit 2; fi ;;
esac
exec "$real" "$@\"""")

    def stub(self, name, body):
        path = self.stubs / name
        path.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
        path.chmod(0o755)

    def archive(self, member, extra=0):
        source = self.root / "source"
        shutil.rmtree(source, ignore_errors=True)
        (source / member).parent.mkdir(parents=True)
        (source / member).write_text("echo new\n")
        for i in range(extra):
            (source / f"{'n' * 80}{i:04}").touch()
        path = self.root / "saved.tar.gz"
        with tarfile.open(path, "w:gz") as package:
            for item in sorted(source.iterdir()):
                package.add(item, item.name)
        return path

    def restore(self, example, **env):
        doc, heading, index = example
        text = (REFERENCES / doc).read_text(encoding="utf-8")
        section = re.split(r"\n#{2,3} ", text.split(f"\n{heading}\n", 1)[1])[0]
        script = re.findall(r"```bash\n(.*?)```", section, re.S)[index]
        script, count = re.subn(r"/backups/\w+(/\w+)?\.tar\.gz", f"{self.root}/saved.tar.gz", script)
        self.assertEqual(count, 1)
        script = script.replace("/backups/restore", f"{self.root}/backups/restore")
        script = script.replace("/path/to/restore", f"{self.root}/restore")
        script = script.replace('"/mnt/newroot"', f'"{self.root}/mnt/newroot"')
        script = script.replace("-C /mnt ", f'-C "{self.root}/mnt" ')
        script = script.replace("-C / ", f'-C "{self.root}" ')
        # Never let an unexpected path reach the real system.
        self.assertNotRegex(script, r"-C /|\"/(mnt|backups|path)")
        (self.root / "count").unlink(missing_ok=True)
        return subprocess.run(
            ["bash", "-c", script], cwd=self.root, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=30,
            env={"PATH": f"{self.stubs}:{os.environ['PATH']}", "HOME": f"{self.root}/home/alice",
                 "TMPDIR": str(self.root), "COUNT": f"{self.root}/count", **env},
        )

    def existing(self, example):
        """Create the file that the archive would overwrite."""
        member = MEMBER.get(example, "home/alice/.bashrc")
        old = self.root / EXAMPLES[example][0] / member
        old.parent.mkdir(parents=True, exist_ok=True)
        old.write_text("echo old\n")
        return member, old

    def assert_failed(self, result):
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertNotRegex(result.stdout, "已恢复|已解压|echo new")

    def leftovers(self):
        found = [p.name for p in self.root.glob("tmp.*")]
        for name in ("restore", "backups/restore"):
            found += [p.name for p in (self.root / name).glob("*.??????")]
        return found

    def test_damaged_archive_keeps_existing_files(self):
        for example in EXAMPLES:
            for damage in ("truncated", "empty", "missing"):
                with self.subTest(example=example, damage=damage):
                    member, old = self.existing(example)
                    saved = self.archive(member)
                    if damage == "missing":
                        saved.unlink()
                    else:
                        saved.write_bytes(saved.read_bytes()[:-5] if damage == "truncated" else b"")
                    self.assert_failed(self.restore(example))
                    self.assertEqual(old.read_text(), "echo old\n")
                    self.assertEqual(self.leftovers(), [])

    def test_inherited_exclusion_stops_before_extraction(self):
        for example in EXAMPLES:
            with self.subTest(example=example):
                member, old = self.existing(example)
                # Another member still passes the nonempty archive check.
                self.archive(member, extra=1)
                result = self.restore(example, TAR_OPTIONS="--exclude=.bashrc")
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn("TAR_OPTIONS", result.stderr)
                self.assertFalse((self.root / "count").exists())
                self.assertEqual(old.read_text(), "echo old\n")
                self.assertEqual(self.leftovers(), [])

    def test_no_members_stops_before_extraction(self):
        saved = self.root / "saved.tar.gz"
        with tarfile.open(saved, "w:gz"):
            pass
        self.assertGreater(saved.stat().st_size, 0)
        for example in EXAMPLES:
            with self.subTest(example=example):
                _, old = self.existing(example)
                result = self.restore(example)
                self.assert_failed(result)
                self.assertFalse((self.root / "count").exists())
                self.assertNotIn("old", result.stdout)
                self.assertEqual(old.read_text(), "echo old\n")
                self.assertEqual(self.leftovers(), [])

    def test_single_empty_member_can_be_restored(self):
        for kind in (tarfile.DIRTYPE, tarfile.REGTYPE):
            with self.subTest(kind=kind):
                member = tarfile.TarInfo("empty")
                member.type = kind
                member.mode = 0o700
                with tarfile.open(self.root / "saved.tar.gz", "w:gz") as archive:
                    archive.addfile(member)
                result = self.restore(WORKSPACE)
                self.assertEqual(result.returncode, 0, result.stderr)
                stage = Path(result.stdout.splitlines()[-1].split("：", 1)[1])
                if kind == tarfile.DIRTYPE:
                    self.assertTrue((stage / "empty").is_dir())
                else:
                    self.assertEqual((stage / "empty").read_bytes(), b"")

    @unittest.skipUnless(os.geteuid() == 0, "restoring owners needs root")
    def test_system_restore_keeps_numeric_owners(self):
        member = tarfile.TarInfo("data")
        # The rescue system also has this name, with another ID.
        member.uname = member.gname = "root"
        member.uid, member.gid = 990, 991
        with tarfile.open(self.root / "saved.tar.gz", "w:gz") as archive:
            archive.addfile(member)
        for example in (SYSTEM, BARE_METAL):
            with self.subTest(example=example):
                target = self.root / EXAMPLES[example][0]
                target.mkdir(parents=True, exist_ok=True)
                result = self.restore(example)
                self.assertEqual(result.returncode, 0, result.stderr)
                restored = (target / "data").stat()
                self.assertEqual((restored.st_uid, restored.st_gid), (990, 991))

    def test_system_restore_asks_tar_for_numeric_owners(self):
        self.stub("tar", f"""case "$1" in -x*) printf '%s\\n' "$@" > "$COUNT.args" ;; esac
exec {shutil.which("tar")} "$@\"""")
        for example in (SYSTEM, BARE_METAL):
            with self.subTest(example=example):
                (self.root / EXAMPLES[example][0]).mkdir(parents=True, exist_ok=True)
                self.archive("data")
                self.restore(example)
                self.assertIn("--numeric-owner", (self.root / "count.args").read_text().split())

    def test_failed_extraction_is_reported(self):
        for example, (_, staged) in EXAMPLES.items():
            with self.subTest(example=example):
                member, old = self.existing(example)
                self.archive(member)
                self.assert_failed(self.restore(example, EXTRACT_OK="0"))
                if staged or example == DOTFILES:
                    self.assertEqual(old.read_text(), "echo old\n")
                self.assertEqual(self.leftovers(), [])

    def test_dotfiles_final_step_failure_is_reported(self):
        member, _ = self.existing(DOTFILES)
        self.archive(member)
        result = self.restore(DOTFILES, EXTRACT_OK="1")
        self.assert_failed(result)
        self.assertIn("可能已被覆盖", result.stderr)
        self.assertEqual(self.leftovers(), [])

    def test_unmounted_target_disk_is_not_written(self):
        for example in (SYSTEM, BARE_METAL):
            with self.subTest(example=example):
                member, old = self.existing(example)
                self.archive(member)
                self.assert_failed(self.restore(example, MOUNT_RC="32"))
                self.assertEqual(old.read_text(), "echo old\n")

    def test_good_archives_are_restored(self):
        for example, (_, staged) in EXAMPLES.items():
            # The long list does not fit in a pipe, so a preview that exits early would fail.
            for extra in (0, 1500):
                with self.subTest(example=example, extra=extra):
                    member, old = self.existing(example)
                    self.archive(member, extra)
                    result = self.restore(example)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    if not staged:
                        self.assertEqual(old.read_text(), "echo new\n")
                        self.assertEqual(self.leftovers(), [])
                        continue
                    self.assertLessEqual(len(result.stdout.splitlines()), 31)
                    self.assertEqual(old.read_text(), "echo old\n")
                    target = Path(result.stdout.splitlines()[-1].split("：", 1)[1])
                    self.assertEqual((target / member).read_text(), "echo new\n")
                    self.assertEqual(target.stat().st_mode & 0o777, 0o700)
                    shutil.rmtree(target)


if __name__ == "__main__":
    unittest.main()
