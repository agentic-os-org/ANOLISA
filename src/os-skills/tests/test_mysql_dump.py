"""Run the mysql-admin dump recipes against a local mysqldump stub."""

import subprocess
import tempfile
import unittest
from pathlib import Path


SKILL = Path(__file__).resolve().parents[1] / "devops/mysql-admin"
SCRIPT = SKILL / "scripts/mysql_dump.sh"


class MysqlDumpTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="mysql backup ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.out = self.root / "dump directory"
        self.out.mkdir()
        stub = self.root / "mysqldump"
        stub.write_text(
            "#!/bin/bash\n"
            'printf "%s\\n" "$@" > "$ARGS"\n'
            'echo "INSERT INTO items VALUES (42);"\n'
            'echo "-- Dump completed on 2026-01-01 00:00:00"\n'
            'if [[ $TRUNCATED == 1 ]]; then echo "partial"; fi\n'
            'exit "$STATUS"\n',
            encoding="utf-8",
        )
        stub.chmod(0o700)

    def dump(self, *args, status=0, truncated=False):
        return subprocess.run(
            ["bash", str(SCRIPT), *args],
            cwd=self.out,
            env={
                "PATH": f"{self.root}:/usr/bin:/bin",
                "ARGS": str(self.root / "args"),
                "STATUS": str(status),
                "TRUNCATED": str(int(truncated)),
            },
            text=True,
            capture_output=True,
            timeout=5,
        )

    def test_both_anchors_and_same_day_retry_keep_distinct_private_dumps(self):
        defaults = "--defaults-extra-file=/etc/mysql/my settings.cnf"
        for mode in ("gtid", "filepos", "gtid"):
            with self.subTest(mode=mode):
                result = self.dump(defaults, mode, "sales reports")
                self.assertEqual(result.returncode, 0, result.stderr)
                args = (self.root / "args").read_text().splitlines()
                self.assertEqual(args[0], defaults)
                self.assertEqual(args[-2:], ["--", "sales reports"])
                self.assertIn("--single-transaction", args)
                self.assertIn("--set-gtid-purged=" + ("ON" if mode == "gtid" else "OFF"), args)
                self.assertEqual("--source-data=2" in args, mode == "filepos")
                for flag in ("--routines", "--triggers", "--events", "--comments", "--dump-date"):
                    self.assertIn(flag, args)
                dump = self.out / result.stdout.rstrip("\n")
                self.assertTrue(dump.name.endswith(".sql"))
                self.assertEqual(dump.stat().st_mode & 0o777, 0o600)
                self.assertIn(b"INSERT INTO items", dump.read_bytes())
        self.assertEqual(len(list(self.out.iterdir())), 3)

    def test_failed_or_incomplete_dump_leaves_only_prior_backup(self):
        first = self.dump("gtid", "sales")
        self.assertEqual(first.returncode, 0, first.stderr)
        prior = self.out / first.stdout.rstrip("\n")
        prior.write_bytes(b"known good")
        for status, truncated in ((7, False), (0, True)):
            with self.subTest(status=status):
                result = self.dump("gtid", "sales", status=status, truncated=truncated)
                self.assertEqual(result.returncode, status or 1)
                self.assertEqual(result.stdout, "")
                self.assertEqual(list(self.out.iterdir()), [prior])
                self.assertEqual(prior.read_bytes(), b"known good")

    def test_rejects_unknown_mode_or_invalid_scope_before_dump(self):
        for args in (("auto", "sales"), ("gtid", ""), ("filepos", "other/db"), ("gtid",)):
            self.assertEqual(self.dump(*args).returncode, 2)
        self.assertFalse((self.root / "args").exists())
        self.assertEqual(list(self.out.iterdir()), [])
