# SPDX-License-Identifier: Apache-2.0
"""Run the documented PostgreSQL restores against stub clients, without a server."""

import gzip
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

GUIDE = Path(__file__).resolve().parents[1] / "system-admin/backup-restore/references/workspace.md"
SINGLE, ALL = "单个数据库", "所有数据库"
# The bootstrap role is always in a pg_dumpall archive and in the target cluster.
DUMPS = {
    SINGLE: "--\nCREATE TABLE t (v text);\nSELECT 1;\n",
    ALL: "--\nCREATE ROLE alice;\nCREATE ROLE postgres;\nALTER ROLE postgres WITH SUPERUSER;\n"
         "COPY t (v) FROM stdin;\nCREATE ROLE postgres;\n\\.\n",
}
# Like psql, continue after an SQL error and exit 0 unless ON_ERROR_STOP is set.
PSQL = r"""echo "$*" >> "$OUT/args"
case " $* " in
    *" -c "*) printf '%s' "$EXISTING"; exit "${QUERY_RC:-0}" ;;
esac
while IFS= read -r line; do
    printf '%s\n' "$line" >> "$OUT/applied"
    case "$line" in
        "SELECT 1/0;") case " $* " in *" ON_ERROR_STOP=1 "*) exit 3 ;; esac ;;
    esac
done
exit 0"""


@unittest.skipUnless(shutil.which("bash") and shutil.which("gzip"), "needs bash and gzip")
class WorkspacePostgresRestoreTests(unittest.TestCase):
    def restore(self, kind, data, **env):
        tmp = tempfile.TemporaryDirectory(prefix="pg restore ")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        for name, body in (("psql", PSQL), ("createdb", 'echo "$*" >> "$OUT/created"; exit "${CREATE_RC:-0}"')):
            stub = root / name
            stub.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
            stub.chmod(0o755)
        section = GUIDE.read_text(encoding="utf-8").split("\n### PostgreSQL 恢复\n", 1)[1]
        section = section.split(f"\n#### {kind}\n", 1)[1]
        script = re.search(r"```bash\n(.*?)```", section, re.S).group(1)
        script, count = re.subn(r"/backups/db/pg_\w+\.sql\.gz", str(root / "dump.sql.gz"), script)
        self.assertEqual(count, 1)
        (root / "dump.sql.gz").write_bytes(data)
        result = subprocess.run(
            ["bash", "-c", script], cwd=root, stdin=subprocess.DEVNULL, capture_output=True,
            text=True, timeout=30,
            env={"PATH": f"{root}:{os.environ['PATH']}", "OUT": str(root), "DB_NAME": "new db", **env},
        )
        logs = (root / name for name in ("applied", "created", "args"))
        return (result, *(log.read_text() if log.exists() else "" for log in logs))

    def test_complete_archives_are_restored(self):
        for kind, dump in DUMPS.items():
            with self.subTest(kind=kind):
                result, applied, created, args = self.restore(kind, gzip.compress(dump.encode()))
                self.assertEqual(result.returncode, 0, result.stderr)
                # Only the first role statement is dropped, not the same text in table data.
                expected = dump.replace("CREATE ROLE postgres;\n", "", 1)
                self.assertEqual(applied, expected)
                self.assertEqual("--single-transaction" in args, kind == SINGLE)
                self.assertEqual(created, "-U postgres -T template0 -- new db\n" if kind == SINGLE else "")

    def test_sql_error_stops_and_fails(self):
        for kind, dump in DUMPS.items():
            with self.subTest(kind=kind):
                data = gzip.compress((dump + "SELECT 1/0;\nSELECT 2;\n").encode())
                result, applied, _, _ = self.restore(kind, data)
                self.assertEqual(result.returncode, 3, result.stderr)
                self.assertNotIn("SELECT 2;", applied)

    def test_empty_archive_stops_before_database_access(self) -> None:
        for kind in (SINGLE, ALL):
            with self.subTest(kind=kind):
                result, applied, created, args = self.restore(kind, gzip.compress(b""))
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual((applied, created, args), ("", "", ""))

    def test_damaged_archive_changes_nothing(self) -> None:
        for kind, dump in DUMPS.items():
            with self.subTest(kind=kind):
                data = gzip.compress(dump.encode())[:-5]
                result, applied, created, args = self.restore(kind, data)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual((applied, created, args), ("", "", ""))

    def test_decompression_failure_during_restore_is_reported(self):
        for kind, dump in DUMPS.items():
            with self.subTest(kind=kind):
                # The archive passes the check, then reading it fails.
                result, _, _, _ = self.restore(
                    kind, gzip.compress(dump.encode()),
                    **{"BASH_FUNC_gunzip%%": "() { command gunzip \"$@\"; return 1; }"})
                self.assertNotEqual(result.returncode, 0)

    def test_existing_database_or_cluster_is_left_alone(self):
        cases = ((SINGLE, {"CREATE_RC": "1"}), (ALL, {"EXISTING": "myapp"}), (ALL, {"QUERY_RC": "2"}))
        for kind, env in cases:
            with self.subTest(kind=kind, env=env):
                result, applied, _, _ = self.restore(kind, gzip.compress(DUMPS[kind].encode()), **env)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(applied, "")


if __name__ == "__main__":
    unittest.main()
