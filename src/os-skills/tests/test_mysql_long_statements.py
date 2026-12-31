# SPDX-License-Identifier: Apache-2.0
"""Run both documented long-statement queries against processlist fixtures."""

import re
import sqlite3
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1] / "devops/mysql-admin"


class MysqlLongStatementTests(unittest.TestCase):
    def check_statements(self, rows, expected_ids):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript(
            """
            ATTACH DATABASE ':memory:' AS performance_schema;
            CREATE TABLE performance_schema.processlist (
                id, user, host, db, command, time, state, info
            );
            """
        )
        db.executemany(
            "INSERT INTO performance_schema.processlist (id, command, time, info) "
            "VALUES (?, ?, ?, ?)",
            rows,
        )
        # SQLite reserves LEFT as a join keyword. Quote the function name only.
        db.create_function("LEFT", 2, lambda s, n: s[:n] if s is not None else None)
        for name in ("SKILL.md", "references/diagnostics-quickref.md"):
            with self.subTest(guide=name):
                queries = re.findall(
                    r"SELECT\s+id\b[^;]*FROM\s+performance_schema\.processlist\b[^;]*;",
                    (SKILL / name).read_text(encoding="utf-8"),
                    re.IGNORECASE,
                )
                self.assertEqual(len(queries), 1)
                sql = queries[0].replace("LEFT(", '"LEFT"(')
                self.assertEqual([row[0] for row in db.execute(sql)], expected_ids)

    def test_background_threads_and_the_time_boundary(self):
        self.check_statements(
            [
                (1, "Daemon", 137, None),
                (2, "Binlog Dump", 2144, None),
                (3, "Binlog Dump", 2086, None),
                (4, "Sleep", 95, None),
                (5, "Query", 60, "SELECT * FROM a"),
                (6, "Query", 61, "SELECT * FROM b"),
                (7, "Execute", 90, "SELECT * FROM c"),
            ],
            [7, 6],
        )

    def test_limit_applies_to_statements_only(self):
        senders = [(i, "Binlog Dump", 2000 + i, None) for i in range(20)]
        queries = [(i, "Query", i, "SELECT * FROM t") for i in range(61, 82)]
        self.check_statements(senders + queries, list(range(81, 61, -1)))


if __name__ == "__main__":
    unittest.main()
