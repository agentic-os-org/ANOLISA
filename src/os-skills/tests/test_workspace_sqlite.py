# SPDX-License-Identifier: Apache-2.0
"""Exercise the documented workspace backup with the SQLite CLI."""

import os
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path

GUIDE = Path(__file__).resolve().parents[1] / "system-admin/backup-restore/references/workspace.md"


@unittest.skipUnless(shutil.which("sqlite3") and shutil.which("bash"), "requires sqlite3 and Bash")
class WorkspaceSQLiteTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.source = self.root / "source.db"
        self.dest = self.root / "backups"
        self.dest.mkdir()
        self.archive = self.dest / "sqlite_20261201_123456.db"
        self.archive.write_bytes(b"previous")

    def backup(self, *, conditional=False):
        section = GUIDE.read_text(encoding="utf-8").split("### SQLite\n", 1)[1]
        script = section.split("```bash\n", 1)[1].split("```", 1)[0]
        script = script.replace("/path/to/database.db", str(self.source)).replace("/backups/db", str(self.dest))
        if conditional:
            # Bash disables errexit for commands tested by an if statement.
            script = f"if {script}\nthen exit 0; else exit 1; fi"
        return subprocess.run(
            ["bash", "-c", "date() { echo 20261201_123456; }\n" + script],
            cwd=self.root, text=True, capture_output=True, timeout=10,
            stdin=subprocess.DEVNULL, env={"PATH": os.environ["PATH"], "HOME": str(self.root)},
        )

    def assert_previous_kept(self, **kwargs):
        result = self.backup(**kwargs)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertEqual(list(self.dest.iterdir()), [self.archive])
        self.assertEqual(self.archive.read_bytes(), b"previous")

    def test_missing_or_empty_source(self):
        self.assert_previous_kept()
        self.assertFalse(self.source.exists())
        self.source.touch()
        self.assert_previous_kept()

    def test_failed_copy_in_a_condition(self):
        self.source.write_bytes(b"not a database" * 200)
        self.assert_previous_kept(conditional=True)

    def test_damaged_table_page(self):
        db = sqlite3.connect(self.source)
        try:
            db.execute("CREATE TABLE sample (value INTEGER)")
            page = db.execute("SELECT rootpage FROM sqlite_master WHERE name='sample'").fetchone()[0]
            size = db.execute("PRAGMA page_size").fetchone()[0]
        finally:
            db.close()
        # The backup API can copy an invalid page without reading its rows.
        with self.source.open("r+b") as stream:
            stream.seek((page - 1) * size)
            stream.write(b"\x00")
        self.assert_previous_kept()

    def test_valid_retry_includes_committed_wal_rows(self):
        self.dest = self.dest.rename(self.root / "team's backups")
        self.archive = self.dest / self.archive.name
        db = sqlite3.connect(self.source)
        self.addCleanup(db.close)
        self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
        db.execute("CREATE TABLE sample (value INTEGER)")
        db.execute("INSERT INTO sample VALUES (42)")
        db.commit()
        result = self.backup()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), str(self.archive))
        self.assertEqual(list(self.dest.iterdir()), [self.archive])
        restored = sqlite3.connect(self.archive.as_uri() + "?mode=ro", uri=True)
        self.addCleanup(restored.close)
        self.assertEqual(restored.execute("SELECT value FROM sample").fetchall(), [(42,)])
