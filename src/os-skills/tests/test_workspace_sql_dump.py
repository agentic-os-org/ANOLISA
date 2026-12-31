# SPDX-License-Identifier: Apache-2.0
"""Exercise the workspace SQL examples with temporary files and no database."""

import gzip
import os
import shutil
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1] / "system-admin/backup-restore"
GUIDE = (SKILL / "references/workspace.md").read_text(encoding="utf-8")
MYSQL = "MySQL / MariaDB"
RESTORE = MYSQL + " 恢复"


class WorkspaceDumpTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="dump test ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.out = self.root / "db"
        self.out.mkdir()
        for tool in ("mysqldump", "pg_dump", "pg_dumpall"):
            self.stub(tool, 'echo "sample SQL"; exit "$DUMP_RC"')
        self.stub("mysql", 'cat > "$HOME/restored"')
        self.stub("date", "echo 20261201_123456")

    def stub(self, name, body):
        path = self.root / name
        path.write_text("#!/bin/sh\n" + body + "\n")
        path.chmod(0o755)

    def run_example(self, section, status=0):
        block = GUIDE.split(f"### {section}\n", 1)[1].split("```bash\n", 1)[1].split("```", 1)[0]
        block = block.replace("/backups/db", str(self.out))
        return subprocess.run(
            ["bash", "-c", block], cwd=SKILL, text=True, capture_output=True,
            stdin=subprocess.DEVNULL, timeout=10,
            env=dict(os.environ, HOME=str(self.root), PATH=f"{self.root}:/usr/bin:/bin",
                     DUMP_RC=str(status), DB_NAME="myapp"),
        )

    def test_empty_dump_is_not_published(self):
        for section, tool in ((MYSQL, "mysqldump"), ("PostgreSQL", "pg_dump")):
            with self.subTest(section=section):
                self.stub(tool, "exit 0")
                result = self.run_example(section)
                self.assertNotEqual(result.returncode, 0, result.stderr)
                self.assertIn("empty", result.stderr)
                self.assertEqual(list(self.out.iterdir()), [])

    def assert_restore_rejects_source(self, data: bytes) -> None:
        source = self.out / "mysql_myapp_20240315.sql.gz"
        source.write_bytes(data)
        self.stub("mysqldump", 'touch "$HOME/dump-started"; echo "sample SQL"')
        result = self.run_example(RESTORE)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.root / "dump-started").exists())
        self.assertFalse((self.root / "restored").exists())
        self.assertEqual(list(self.out.iterdir()), [source])

    def test_empty_source_stops_before_safety_dump(self) -> None:
        self.assert_restore_rejects_source(gzip.compress(b""))

    def test_truncated_source_stops_before_safety_dump(self) -> None:
        self.assert_restore_rejects_source(gzip.compress(b"SELECT 1;")[:-5])

    def test_empty_safety_dump_stops_restore(self):
        source = self.out / "mysql_myapp_20240315.sql.gz"
        source.write_bytes(gzip.compress(b"restore me"))
        self.stub("mysqldump", "exit 0")
        result = self.run_example(RESTORE)
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.root / "restored").exists())
        self.assertEqual(list(self.out.iterdir()), [source])

    def test_truncated_gzip_with_output_is_not_published(self):
        self.stub(
            "gzip",
            'if [ "$#" -gt 0 ]; then exec /usr/bin/gzip "$@"; fi\n/usr/bin/gzip | head -c -1',
        )
        result = self.run_example(MYSQL)
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertEqual(list(self.out.iterdir()), [])

    def test_partial_dump_is_not_published(self):
        for section in (MYSQL, "PostgreSQL"):
            with self.subTest(section=section):
                result = self.run_example(section, 19)
                self.assertEqual(result.returncode, 19, result.stderr)
                self.assertEqual(list(self.out.iterdir()), [])

    def test_failed_safety_dump_stops_restore(self):
        source = self.out / "mysql_myapp_20240315.sql.gz"
        source.write_bytes(gzip.compress(b"restore me"))
        result = self.run_example(RESTORE, 19)
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.root / "restored").exists())
        self.assertEqual(list(self.out.iterdir()), [source])

    def test_compressor_failure_leaves_no_archive(self):
        self.stub("gzip", "cat; exit 17")
        result = self.run_example(MYSQL)
        self.assertEqual(result.returncode, 17, result.stderr)
        self.assertEqual(list(self.out.iterdir()), [])

    def test_successful_safety_dump_allows_restore(self):
        source = self.out / "mysql_myapp_20240315.sql.gz"
        source.write_bytes(gzip.compress(b"restore me"))
        result = self.run_example(RESTORE)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / "restored").read_bytes(), b"restore me")
        backup = self.out / "pre_restore_20261201_123456.sql.gz"
        self.assertEqual(gzip.decompress(backup.read_bytes()), b"sample SQL\n")

    def test_success_and_same_second_retry(self):
        result = self.run_example("PostgreSQL")
        self.assertEqual(result.returncode, 0, result.stderr)
        files = sorted(self.out.iterdir())
        self.assertEqual(len(files), 2)
        for archive in files:
            self.assertEqual(gzip.decompress(archive.read_bytes()), b"sample SQL\n")
            self.assertEqual(archive.stat().st_mode & 0o777, 0o600)
        self.stub("pg_dump", "echo replacement")
        self.assertNotEqual(self.run_example("PostgreSQL").returncode, 0)
        self.assertEqual(sorted(self.out.iterdir()), files)
        for archive in files:
            self.assertEqual(gzip.decompress(archive.read_bytes()), b"sample SQL\n")

    def test_dump_stage_does_not_read_script_stdin(self):
        self.stub("mysqldump", 'printf "SQL\\n"; cat')
        block = GUIDE.split(f"### {MYSQL}\n", 1)[1].split("```bash\n", 1)[1].split("```", 1)[0]
        block = block.replace("/backups/db", str(self.out))
        result = subprocess.run(
            ["bash", "-c", block], cwd=SKILL, text=True, capture_output=True,
            input="secret-input\n", timeout=10,
            env=dict(os.environ, HOME=str(self.root), PATH=f"{self.root}:/usr/bin:/bin",
                     DUMP_RC="0", DB_NAME="myapp"),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        archives = sorted(self.out.iterdir())
        self.assertEqual(len(archives), 2)
        for archive in archives:
            self.assertEqual(gzip.decompress(archive.read_bytes()), b"SQL\n")

    @unittest.skipUnless(
        os.name == "posix" and shutil.which("setsid"),
        "requires POSIX pty and util-linux setsid",
    )
    def test_dump_stage_reads_password_from_terminal(self):
        import pty

        bash = shutil.which("bash")
        self.assertIsNotNone(bash)
        out_dir, tmp_dir = self.root / "pty-out", self.root / "pty-tmp"
        out_dir.mkdir()
        tmp_dir.mkdir()
        self.stub("mysqldump", 'printf "SQL\\n"; IFS= read -r line; printf "PW:%s\\n" "$line"')
        self.stub("gzip", 'if [ "$1" = "-dc" ]; then exec cat "$3"; else exec cat; fi')
        master, slave = pty.openpty()
        env = {"HOME": str(self.root), "TMPDIR": str(tmp_dir), "PATH": f"{self.root}:/usr/bin:/bin"}
        proc = subprocess.Popen(
            [bash, str(SKILL / "scripts/dump_sql_gzip.sh"), str(out_dir / "backup.sql.gz"), "mysqldump", "myapp"],
            cwd=self.root, env=env, stdin=slave, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        os.close(slave)
        try:
            os.write(master, b"secret\n")
            stdout, stderr = proc.communicate(timeout=10)
        finally:
            os.close(master)
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        self.assertEqual(proc.returncode, 0, stdout + stderr)
        archive = out_dir / "backup.sql.gz"
        self.assertTrue(archive.exists())
        self.assertEqual(archive.read_bytes(), b"SQL\nPW:secret\n")

    @unittest.skipUnless(os.name == "posix", "requires POSIX signals")
    def test_sigterm_stops_workspace_example_and_cleans_up(self):
        ready, log = self.root / "dump_ready", self.root / "calls.log"
        self.stub(
            "mysqldump",
            'printf "call %s\\n" "$*" >> "$CALL_LOG"\n'
            'printf "%s\\n" "$PPID" > "$READY_FILE.tmp"\n'
            'mv "$READY_FILE.tmp" "$READY_FILE"\n'
            'exec sleep 30',
        )
        block = GUIDE.split(f"### {MYSQL}\n", 1)[1].split("```bash\n", 1)[1].split("```", 1)[0]
        block = block.replace("/backups/db", str(self.out))
        env = dict(
            os.environ, HOME=str(self.root), PATH=f"{self.root}:/usr/bin:/bin",
            DB_NAME="myapp", READY_FILE=str(ready), CALL_LOG=str(log),
        )
        proc = subprocess.Popen(
            ["bash", "-c", block], cwd=SKILL, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, env=env,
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
        self.assertEqual(len(log.read_text(encoding="utf-8").splitlines()), 1)
        self.assertEqual(list(self.out.iterdir()), [])
