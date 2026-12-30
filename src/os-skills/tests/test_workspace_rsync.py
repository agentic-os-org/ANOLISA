# SPDX-License-Identifier: Apache-2.0
"""Round-trip the rsync examples locally, without a server or user data."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

GUIDE = (Path(__file__).resolve().parents[1] /
         "system-admin/backup-restore/references/workspace.md").read_text(encoding="utf-8")
BACKUP = "方法二：rsync 增量同步"
RESTORE = "从 rsync 备份恢复"


@unittest.skipUnless(shutil.which("rsync") and shutil.which("bash"), "needs rsync and bash")
class WorkspaceRsyncTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.src = self.root / "project"
        self.src.mkdir()
        self.dest = self.root / "backups"
        self.dest.mkdir()

    def example(self, heading, previous="", selected="", success=True):
        script = GUIDE.split(f"### {heading}\n", 1)[1].split("```bash\n", 1)[1].split("```", 1)[0]
        script = (script.replace("/path/to/project", str(self.src))
                  .replace("/path/to/restore", str(self.root / "restore"))
                  .replace("/backups", str(self.dest))
                  .replace('PREVIOUS=""', 'PREVIOUS="$PRIOR"')
                  .replace('SNAPSHOT=""', 'SNAPSHOT="$SELECTED"'))
        result = subprocess.run(
            ["bash", "-c", "date() { echo 20240315_120000; }\n" + script],
            cwd=self.root, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10,
            env={"PATH": os.environ["PATH"], "PRIOR": str(previous), "SELECTED": str(selected)},
        )
        if not success:
            self.assertNotEqual(result.returncode, 0, result.stdout)
            return
        self.assertEqual(result.returncode, 0, result.stderr)
        path = Path(result.stdout.strip())
        self.assertIn(self.root, path.parents)
        self.assertTrue(path.is_dir())
        return path

    def test_two_versions_in_one_second_restore_independently(self):
        old = {"edited": "v1", "stable file": "same", "removed": "gone"}
        for name, value in old.items():
            (self.src / name).write_text(value)
        (self.src / "node_modules").mkdir()
        (self.src / "node_modules/cache").touch()
        first = self.example(BACKUP)
        edited = self.src / "edited"
        before = edited.stat()
        edited.write_text("v2")
        os.utime(edited, ns=(before.st_atime_ns, before.st_mtime_ns))
        (self.src / "removed").unlink()
        (self.src / "new").write_text("added")
        second = self.example(BACKUP, previous=first)
        self.assertNotEqual(first, second)
        self.assertTrue((first / "stable file").samefile(second / "stable file"))
        new = {"edited": "v2", "stable file": "same", "new": "added"}
        for snapshot, expected in ((first, old), (second, new)):
            restored = self.example(RESTORE, selected=snapshot)
            self.assertEqual({p.name: p.read_text() for p in restored.iterdir()}, expected)
            self.assertFalse((restored / "stable file").samefile(first / "stable file"))

    def test_failed_sync_leaves_only_the_previous_complete_tree(self):
        (self.src / "keep").write_text("original")
        previous = self.example(BACKUP)
        self.src.rename(self.root / "unavailable")
        self.example(BACKUP, previous=previous, success=False)
        self.assertEqual(list(self.dest.glob("snapshots/*/tree")), [previous])
        self.assertEqual((previous / "keep").read_text(), "original")

    def test_missing_selection_does_not_create_a_restore_directory(self):
        self.example(RESTORE, success=False)
        self.assertFalse((self.root / "restore").exists())
