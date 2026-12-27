# SPDX-License-Identifier: Apache-2.0
"""Exercise the documented replica status check without starting a database."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1] / "devops/mysql-admin"
HELPER = SKILL / "scripts/mysql_replica_status.sh"
HEADER = (
    "Source_Host\tReplica_IO_Running\tReplica_SQL_Running\tSeconds_Behind_Source"
    "\tLast_IO_Error\tLast_SQL_Error\tChannel_Name\n"
)
ROWS = (
    "one\tYes\tYes\t0\t\t\teast\n"
    "two\tConnecting\tNo\tNULL\tread failed\tapply failed\twest\n"
)


@unittest.skipUnless(
    os.name == "posix" and shutil.which("bash") and shutil.which("awk"),
    "requires Bash and awk",
)
class ReplicaStatusTests(unittest.TestCase):
    def run_check(self, *args, reply="", rc=0):
        with tempfile.TemporaryDirectory() as directory:
            stub = Path(directory) / "mysql"
            stub.write_text(
                '#!/bin/sh\nprintf "%s\\n" "$@" > args\n'
                'printf "%s" "$REPLY"\n'
                'if [ "$RC" -ne 0 ]; then echo "query failed" >&2; fi\nexit "$RC"\n',
                encoding="utf-8",
            )
            stub.chmod(0o755)
            result = subprocess.run(
                [shutil.which("bash"), str(HELPER), *args],
                cwd=directory,
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
                env={
                    "PATH": f"{directory}:/usr/bin:/bin",
                    "REPLY": reply,
                    "RC": str(rc),
                },
            )
            trace = Path(directory) / "args"
            self.args = (
                trace.read_text(encoding="utf-8").splitlines() if trace.exists() else []
            )
            return result

    def test_mysql_channels_keep_their_own_thread_state_lag_and_errors(self):
        defaults = "--defaults-extra-file=/path with spaces/config.cnf"
        result = self.run_check("mysql", defaults, reply=HEADER + ROWS)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.args,
            [
                defaults,
                "--batch",
                "--skip-raw",
                "--column-names",
                "-e",
                "SHOW REPLICA STATUS",
            ],
        )
        self.assertEqual(
            result.stdout.splitlines()[1:],
            [
                "east\tYes\tYes\t0\t\t",
                "west\tConnecting\tNo\tNULL\tread failed\tapply failed",
            ],
        )

    def test_legacy_mysql_default_channel_and_mariadb_named_connections(self):
        fields = "Slave_SQL_Running\tLast_SQL_Error\tSeconds_Behind_Master\tSlave_IO_Running\tLast_IO_Error"
        for mode, query, key, name in (
            ("mysql-legacy", "SHOW SLAVE STATUS", "Channel_Name", ""),
            ("mariadb", "SHOW ALL SLAVES STATUS", "Connection_name", "orders"),
        ):
            with self.subTest(mode=mode):
                reply = f"{key}\t{fields}\n{name}\tYes\t\t12\tNo\tlost\\nconnection\n"
                result = self.run_check(mode, reply=reply)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.args[-1], query)
                self.assertEqual(
                    result.stdout.splitlines()[1:],
                    [
                        f"{name or '(default)'}\tNo\tYes\t12\tlost\\nconnection\t",
                    ],
                )

    def test_escaped_errors_cannot_split_the_next_channel(self):
        reply = (
            HEADER
            + ROWS.replace("read failed", r"line 1\nline 2\tend")
            + "three\tNo\tNo\tNULL\t\t\t\n"
        )
        result = self.run_check("mysql", reply=reply)
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = result.stdout.splitlines()
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[2].split("\t")[4], r"line 1\nline 2\tend")
        self.assertEqual(rows[3], "(default)\tNo\tNo\tNULL\t\t")

    def test_empty_query_is_distinct_from_failed_query(self):
        empty = self.run_check("mysql")
        self.assertEqual(empty.returncode, 0, empty.stderr)
        self.assertIn("No replication status rows", empty.stdout)
        for reply in ("", HEADER + ROWS):
            with self.subTest(reply=reply):
                failed = self.run_check("mysql", reply=reply, rc=7)
                self.assertEqual(failed.returncode, 7)
                self.assertEqual(failed.stdout, "")
                self.assertIn("query failed", failed.stderr)

    def test_incomplete_rows_or_missing_channel_do_not_claim_success(self):
        malformed = (
            HEADER,
            HEADER + ROWS + "truncated\n",
            HEADER.replace("Channel_Name", "Other") + ROWS,
        )
        for reply in malformed:
            with self.subTest(reply=reply):
                result = self.run_check("mysql", reply=reply)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                self.assertIn("unexpected", result.stderr)

    def test_invalid_arguments_do_not_run_mysql(self):
        invalid = (
            (),
            ("other",),
            ("mysql", "-e"),
            ("mariadb", "--defaults-extra-file="),
            ("mysql", "x", "y"),
        )
        for args in invalid:
            with self.subTest(args=args):
                result = self.run_check(*args)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(self.args, [])

    def test_skill_and_quickref_use_the_same_check(self):
        for path in (SKILL / "SKILL.md", SKILL / "references/diagnostics-quickref.md"):
            with self.subTest(path=path):
                text = path.read_text(encoding="utf-8")
                self.assertIn(
                    'bash "<skill-dir>/scripts/mysql_replica_status.sh" mysql', text
                )
                self.assertIn("mysql-legacy", text)
                self.assertIn("SHOW ALL SLAVES STATUS", text)
