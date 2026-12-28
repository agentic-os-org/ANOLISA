#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Verify dump_sql_gzip.sh signal cleanup, pipeline shutdown, and exit statuses."""

from __future__ import annotations

import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "system-admin/backup-restore/scripts/dump_sql_gzip.sh"
BASH = shutil.which("bash")


def _blocking_stage(stage: str, ready_var: str, payload: str) -> str:
    return (
        f'printf "{stage}_started\\n" >> "$LOG_FILE"\n'
        f'printf "{payload}"\n'
        'sleep 30 >/dev/null 2>&1 &\n'
        'sleep_pid=$!\n'
        f'trap \'kill "$sleep_pid" 2>/dev/null || true; printf "{stage}_stopped\\n" >> "$LOG_FILE"; exit 143\' TERM\n'
        f': > "${ready_var}"\n'
        'wait "$sleep_pid"\n'
    )


BLOCKING_DUMP = _blocking_stage("dump", "DUMP_READY", "partial SQL\\n")
BLOCKING_GZIP = _blocking_stage("gzip", "GZIP_READY", "partial compressed")


def _write_stub(bin_dir: Path, name: str, body: str) -> None:
    path = bin_dir / name
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8", newline="\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


@unittest.skipUnless(os.name == "posix" and BASH, "requires POSIX and Bash")
class DumpSqlGzipSignalTests(unittest.TestCase):
    """Verify HUP/INT/TERM stop dump and gzip, remove temp files, and keep status."""

    def _run_and_signal(
        self, root: Path, sig: signal.Signals, *, dump_cmd: str = "mysqldump",
        dump_body: str = BLOCKING_DUMP, gzip_body: str = BLOCKING_GZIP,
        wait_for: tuple[str, ...] = ("dump_ready", "gzip_ready"),
    ) -> tuple[int, str, str, list[str], Path, Path]:
        bin_dir, out_dir, tmp_dir = root / "bin", root / "out", root / "tmp"
        for d in (bin_dir, out_dir, tmp_dir):
            d.mkdir(exist_ok=True)
        log_file = root / "events.log"
        _write_stub(bin_dir, dump_cmd, dump_body)
        _write_stub(bin_dir, "gzip", gzip_body)
        env = {
            "HOME": str(root), "TMPDIR": str(tmp_dir), "PATH": f"{bin_dir}:/usr/bin:/bin",
            "LOG_FILE": str(log_file), "DUMP_READY": str(root / "dump_ready"),
            "GZIP_READY": str(root / "gzip_ready"),
        }
        proc = subprocess.Popen(
            [BASH, str(SCRIPT), str(out_dir / "backup.sql.gz"), dump_cmd, "myapp"],
            cwd=root, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            ready_files = [root / name for name in wait_for]
            deadline = time.monotonic() + 10.0
            while not all(p.exists() for p in ready_files) and time.monotonic() < deadline and proc.poll() is None:
                time.sleep(0.02)
            for path in ready_files:
                self.assertTrue(path.exists(), f"{path.name} was never created")
            os.kill(proc.pid, sig)
            stdout, stderr = proc.communicate(timeout=10)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        events = log_file.read_text(encoding="utf-8").splitlines() if log_file.exists() else []
        return proc.returncode, stdout, stderr, events, out_dir, tmp_dir

    def test_hup_int_term_stop_active_pipeline_and_clean_up(self) -> None:
        for sig, expected_rc in ((signal.SIGHUP, 129), (signal.SIGINT, 130), (signal.SIGTERM, 143)):
            with self.subTest(signal=sig.name), tempfile.TemporaryDirectory() as tmpdir:
                rc, stdout, stderr, events, out_dir, tmp_dir = self._run_and_signal(Path(tmpdir), sig)
                self.assertEqual(rc, expected_rc, stdout + stderr)
                self.assertEqual(stdout, "")
                self.assertTrue({"dump_stopped", "gzip_stopped"}.issubset(events), events)
                self.assertEqual((list(out_dir.iterdir()), list(tmp_dir.iterdir())), ([], []))

    def test_sigterm_while_gzip_finishing_stops_gzip_and_cleans_up(self) -> None:
        fast_dump = 'printf "complete SQL\\n"\nprintf "dump_done\\n" >> "$LOG_FILE"\nexit 0\n'
        with tempfile.TemporaryDirectory() as tmpdir:
            rc, stdout, stderr, events, out_dir, tmp_dir = self._run_and_signal(
                Path(tmpdir), signal.SIGTERM, dump_body=fast_dump, wait_for=("gzip_ready",),
            )
            self.assertEqual(rc, 143, stdout + stderr)
            self.assertTrue({"dump_done", "gzip_stopped"}.issubset(events), events)
            self.assertEqual((list(out_dir.iterdir()), list(tmp_dir.iterdir())), ([], []))

    def test_sigterm_preserves_existing_archive_and_cleans_temp_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            out_dir = root / "out"
            out_dir.mkdir()
            existing = out_dir / "backup.sql.gz"
            existing.write_bytes(b"known good archive")
            rc, stdout, stderr, events, out_dir, tmp_dir = self._run_and_signal(root, signal.SIGTERM)
            self.assertEqual(rc, 143, stdout + stderr)
            self.assertTrue({"dump_stopped", "gzip_stopped"}.issubset(events), events)
            self.assertEqual(existing.read_bytes(), b"known good archive")
            self.assertEqual(([p.name for p in out_dir.iterdir()], list(tmp_dir.iterdir())), (["backup.sql.gz"], []))

    def test_sigterm_cleans_up_across_supported_dump_commands(self) -> None:
        for dump_cmd in ("mariadb-dump", "pg_dump", "pg_dumpall"):
            with self.subTest(dump_cmd=dump_cmd), tempfile.TemporaryDirectory() as tmpdir:
                rc, stdout, stderr, events, out_dir, tmp_dir = self._run_and_signal(
                    Path(tmpdir), signal.SIGTERM, dump_cmd=dump_cmd,
                )
                self.assertEqual(rc, 143, stdout + stderr)
                self.assertTrue({"dump_stopped", "gzip_stopped"}.issubset(events), events)
                self.assertEqual((list(out_dir.iterdir()), list(tmp_dir.iterdir())), ([], []))

    def test_pipeline_failure_statuses_preserved_and_temp_cleaned(self) -> None:
        for label, dump_rc, gzip_rc, expected_rc in (
            ("dump_fails", 19, 0, 19), ("gzip_fails", 0, 17, 17), ("both_fail", 19, 17, 17),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmpdir:
                root = Path(tmpdir)
                bin_dir, out_dir, tmp_dir = root / "bin", root / "out", root / "tmp"
                for d in (bin_dir, out_dir, tmp_dir):
                    d.mkdir()
                _write_stub(bin_dir, "mysqldump", f'printf "SQL\\n"\nexit {dump_rc}\n')
                _write_stub(bin_dir, "gzip", f'cat >/dev/null\nexit {gzip_rc}\n')
                env = {"HOME": str(root), "TMPDIR": str(tmp_dir), "PATH": f"{bin_dir}:/usr/bin:/bin"}
                proc = subprocess.run(
                    [BASH, str(SCRIPT), str(out_dir / "out.sql.gz"), "mysqldump", "myapp"],
                    cwd=root, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(proc.returncode, expected_rc, proc.stdout + proc.stderr)
                self.assertEqual((list(out_dir.iterdir()), list(tmp_dir.iterdir())), ([], []))

    def test_invalid_output_precedes_signalling_exporter(self) -> None:
        for sig, name in (("HUP", ""), ("INT", "bad\nname"), ("TERM", "out/")):
            with self.subTest(signal=sig), tempfile.TemporaryDirectory() as tmpdir:
                root = Path(tmpdir)
                out = root / "out"
                out.mkdir()
                _write_stub(root, "pg_dump", f': > started\nkill -{sig} "$PPID"\n')
                result = subprocess.run(
                    [BASH, str(SCRIPT), name, "pg_dump"], cwd=str(root),
                    env={"PATH": f"{root}:/usr/bin:/bin", "TMPDIR": tmpdir},
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, timeout=10,
                )
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn(b"dump_sql_gzip: output", result.stderr)
                self.assertEqual(set(root.iterdir()), {out, root / "pg_dump"})
                self.assertEqual(list(out.iterdir()), [])

    def test_signal_after_staging_before_export_cleans_up(self) -> None:
        for sig, code in (("HUP", 129), ("INT", 130), ("TERM", 143)):
            with self.subTest(signal=sig), tempfile.TemporaryDirectory() as tmpdir:
                root = Path(tmpdir)
                out = root / "db backups"
                out.mkdir()
                _write_stub(root, "mkfifo", f'kill -{sig} "$PPID"\nexit 1\n')
                _write_stub(root, "mysqldump", ": > started\n")
                result = subprocess.run(
                    [BASH, str(SCRIPT), "db backups/new.sql.gz", "mysqldump"],
                    cwd=str(root), env={"PATH": f"{root}:/usr/bin:/bin", "TMPDIR": tmpdir},
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, timeout=10,
                )
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertEqual(list(out.iterdir()), [])
                self.assertEqual(set(root.iterdir()), {out, root / "mkfifo", root / "mysqldump"})

    def test_signal_in_linked_parent_preserves_other_dumps(self) -> None:
        for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
            with self.subTest(signal=sig.name), tempfile.TemporaryDirectory() as tmpdir:
                root = Path(tmpdir)
                store = root / "archive store"
                store.mkdir()
                (root / "out").symlink_to(store)
                other = store / ".sql.abcdef"
                other.write_bytes(b"concurrent dump")
                rc, stdout, stderr, events, out, fifo = self._run_and_signal(root, sig)
                self.assertEqual(rc, 128 + sig, stdout + stderr)
                self.assertTrue({"dump_stopped", "gzip_stopped"}.issubset(events), events)
                self.assertTrue(out.is_symlink())
                self.assertEqual(list(store.iterdir()), [other])
                self.assertEqual(other.read_bytes(), b"concurrent dump")
                self.assertEqual(list(fifo.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
