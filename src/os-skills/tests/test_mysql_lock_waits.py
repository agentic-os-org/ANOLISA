# SPDX-License-Identifier: Apache-2.0
"""Exercise the guide's SELECTs on small in-memory copies of the relevant columns."""

import re
import sqlite3
import unittest
from pathlib import Path

GUIDE = Path(__file__).resolve().parents[1] / "devops/mysql-admin/SKILL.md"


class MysqlLockWaitTests(unittest.TestCase):
    def setUp(self):
        text = GUIDE.read_text(encoding="utf-8").split("**Lock waits**", 1)[1]
        self.queries = re.findall(
            r"```sql\n(.*?)```", text.split("**Deadlocks**", 1)[0], re.S
        )
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript(
            """
            ATTACH DATABASE ':memory:' AS information_schema;
            CREATE TABLE information_schema.innodb_trx (
                trx_id, trx_mysql_thread_id, trx_query, trx_wait_started, trx_state
            );
            INSERT INTO information_schema.innodb_trx VALUES
                (1, 101, NULL, NULL, 'RUNNING'),
                (2, 202, 'update a', '09:15', 'LOCK WAIT'),
                (3, 303, 'update b', '09:16', 'LOCK WAIT'),
                (4, 404, 'select c', NULL, 'RUNNING');
            """
        )

    def query(self, marker):
        matches = [sql for sql in self.queries if marker in sql.lower()]
        self.assertEqual(len(matches), 1, marker)
        return self.db.execute(matches[0]).fetchall()

    def test_mysql_and_mariadb_keep_waiters_and_idle_blockers_distinct(self):
        for table, columns in (
            (
                "performance_schema.data_lock_waits",
                "requesting_engine_transaction_id, blocking_engine_transaction_id",
            ),
            (
                "information_schema.innodb_lock_waits",
                "requesting_trx_id, blocking_trx_id",
            ),
        ):
            with self.subTest(table=table):
                if table.startswith("performance_schema."):
                    self.db.execute("ATTACH DATABASE ':memory:' AS performance_schema")
                self.db.execute(f"CREATE TABLE {table} ({columns})")
                self.assertEqual(self.query(table), [])
                self.db.execute(f"INSERT INTO {table} VALUES (2, 1), (3, 4)")
                self.assertCountEqual(
                    self.query(table),
                    [
                        (202, "update a", 101, None, "09:15"),
                        (303, "update b", 404, "select c", "09:16"),
                    ],
                )

    def test_waiters_only_needs_no_lock_table(self):
        self.assertEqual(
            self.query("trx_state"),
            [(202, "update a", "09:15"), (303, "update b", "09:16")],
        )


if __name__ == "__main__":
    unittest.main()
