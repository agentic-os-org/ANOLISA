"""Run the mysql-admin dump recipes against a local mysqldump stub."""

import os
import signal
import subprocess
import tempfile
import time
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

    def test_both_modes_override_partial_dump_defaults_before_database_name(self):
        # A defaults file can suppress rows or DDL without changing the footer.
        extra = "--defaults-extra-file=/etc/mysql/my settings.cnf"
        for mode in ("gtid", "filepos"):
            for defaults in ((), (extra,)):
                with self.subTest(mode=mode, defaults=defaults):
                    result = self.dump(*defaults, mode, "sales")
                    self.assertEqual(result.returncode, 0, result.stderr)
                    args = (self.root / "args").read_text().splitlines()
                    options = args[: args.index("--")]
                    self.assertIn("--no-create-info=0", options)
                    self.assertIn("--no-data=0", options)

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

    @unittest.skipUnless(os.name == "posix", "requires POSIX signals")
    def test_skill_command_sigterm_stops_mysqldump_and_cleans_staged_file(self):
        ready = self.root / "dump_ready"
        stub = self.root / "mysqldump"
        stub.write_text(
            "#!/bin/sh\n"
            'printf "INSERT INTO items VALUES (1);\\n"\n'
            'printf "%s\\n" "$PPID" > "$READY.tmp" && mv "$READY.tmp" "$READY"\n'
            "exec sleep 30\n",
            encoding="utf-8",
        )
        stub.chmod(0o700)
        cmd_line = next(
            line.strip()
            for line in (SKILL / "SKILL.md").read_text(encoding="utf-8").splitlines()
            if 'scripts/mysql_dump.sh" gtid "$DB"' in line
        ).replace("<skill-dir>", SKILL.as_posix())
        proc = subprocess.Popen(
            ["bash", "-c", cmd_line], cwd=self.out,
            env={"PATH": f"{self.root}:/usr/bin:/bin", "DB": "sales", "READY": str(ready)},
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            deadline = time.monotonic() + 10.0
            while not ready.exists() and time.monotonic() < deadline and proc.poll() is None:
                time.sleep(0.02)
            self.assertTrue(ready.exists(), "mysqldump stub did not start")
            os.kill(int(ready.read_text(encoding="utf-8").strip()), signal.SIGTERM)
            stdout, stderr = proc.communicate(timeout=10)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        self.assertEqual(proc.returncode, 143, stdout + stderr)
        self.assertEqual(stdout, "")
        self.assertEqual(list(self.out.iterdir()), [])

    def test_defaults_file_is_optional_and_no_empty_argument_is_passed(self):
        result = self.dump("gtid", "sales")
        self.assertEqual(result.returncode, 0, result.stderr)
        args = (self.root / "args").read_text().splitlines()
        self.assertEqual(args[0], "--single-transaction")
        self.assertNotIn("", args)
        self.assertEqual(args[-2:], ["--", "sales"])

    def test_defaults_file_precedes_the_single_transaction_option(self):
        defaults = "--defaults-extra-file=/etc/mysql/extra.cnf"
        result = self.dump(defaults, "filepos", "sales")
        self.assertEqual(result.returncode, 0, result.stderr)
        args = (self.root / "args").read_text().splitlines()
        self.assertEqual(args[:2], [defaults, "--single-transaction"])
        self.assertIn("--source-data=2", args)
        self.assertIn("--set-gtid-purged=OFF", args)
