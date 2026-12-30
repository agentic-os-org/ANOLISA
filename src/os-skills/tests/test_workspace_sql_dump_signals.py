#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Verify dump_sql_gzip.sh signal cleanup, pipeline shutdown, and exit statuses."""

from __future__ import annotations

import gzip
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
REAL_SETSID = shutil.which("setsid")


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


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        state = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return True
    return state != "Z"


@unittest.skipUnless(os.name == "posix" and BASH, "requires POSIX and Bash")
class DumpSqlGzipSignalTests(unittest.TestCase):
    """Verify HUP/INT/TERM stop dump and gzip, remove temp files, and keep status."""

    def _run_and_signal(
        self, root: Path, sig: signal.Signals, *, dump_cmd: str = "mysqldump",
        dump_body: str = BLOCKING_DUMP, gzip_body: str = BLOCKING_GZIP,
        wait_for: tuple[str, ...] = ("dump_ready", "gzip_ready"),
        term_grace: str = "1",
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
            "GZIP_READY": str(root / "gzip_ready"), "TERM_GRACE_SECONDS": term_grace,
            "CHILD_PID_FILE": str(root / "child.pid"),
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

    def test_signal_stops_readback_before_publication(self) -> None:
        # Only delay the second gzip invocation. The first consumes the dump.
        verifier = (
            'if [ "$#" -eq 0 ]; then exec cat; fi\n'
            'trap \'echo verify_stopped >> "$LOG_FILE"; exit 143\' TERM\n'
            'sleep 3 >/dev/null 2>&1 &\n'
            'worker=$!\n'
            'echo "$worker" > "$CHILD_PID_FILE"\n'
            ': > "$GZIP_READY"\n'
            'wait "$worker"\n'
            'echo verify_finished >> "$LOG_FILE"\n'
            'echo "SELECT 1;"\n'
        )
        for sig, expected in ((signal.SIGHUP, 129), (signal.SIGINT, 130), (signal.SIGTERM, 143)):
            with self.subTest(signal=sig.name), tempfile.TemporaryDirectory() as tmpdir:
                root = Path(tmpdir)
                rc, stdout, stderr, events, out, tmp = self._run_and_signal(
                    root, sig, dump_body='echo "SELECT 1;"\n', gzip_body=verifier, wait_for=("gzip_ready",),
                )
                self.assertEqual(rc, expected, stdout + stderr)
                self.assertEqual(events, ["verify_stopped"])
                self.assertFalse(_pid_alive(int((root / "child.pid").read_text(encoding="utf-8"))))
                self.assertEqual((list(out.iterdir()), list(tmp.iterdir())), ([], []))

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

    def test_signals_escalate_when_dump_ignores_term(self) -> None:
        ignoring_dump = (
            'printf "dump_started\\n" >> "$LOG_FILE"\n'
            'printf "partial SQL\\n"\n'
            'trap "" TERM\n'
            ': > "$DUMP_READY"\n'
            'exec sleep 30\n'
        )
        for sig, expected_rc in ((signal.SIGHUP, 129), (signal.SIGINT, 130), (signal.SIGTERM, 143)):
            with self.subTest(signal=sig.name), tempfile.TemporaryDirectory() as tmpdir:
                rc, stdout, stderr, events, out_dir, tmp_dir = self._run_and_signal(
                    Path(tmpdir), sig, dump_body=ignoring_dump,
                )
                self.assertEqual(rc, expected_rc, stdout + stderr)
                self.assertIn("dump_started", events)
                self.assertIn("gzip_stopped", events)
                self.assertEqual((list(out_dir.iterdir()), list(tmp_dir.iterdir())), ([], []))

    def test_sigterm_escalates_when_gzip_ignores_term(self) -> None:
        ignoring_gzip = (
            'printf "gzip_started\\n" >> "$LOG_FILE"\n'
            'trap "" TERM\n'
            ': > "$GZIP_READY"\n'
            'exec sleep 30\n'
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            rc, stdout, stderr, events, out_dir, tmp_dir = self._run_and_signal(
                Path(tmpdir), signal.SIGTERM, gzip_body=ignoring_gzip,
            )
            self.assertEqual(rc, 143, stdout + stderr)
            self.assertIn("gzip_started", events)
            self.assertIn("dump_stopped", events)
            self.assertEqual((list(out_dir.iterdir()), list(tmp_dir.iterdir())), ([], []))

    def test_sigterm_kills_stage_descendants(self) -> None:
        descendant_dump = (
            'printf "dump_started\\n" >> "$LOG_FILE"\n'
            'printf "partial SQL\\n"\n'
            'trap "" TERM\n'
            'sleep 30 &\n'
            'echo $! > "$CHILD_PID_FILE"\n'
            ': > "$DUMP_READY"\n'
            'wait\n'
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            rc, stdout, stderr, events, out_dir, tmp_dir = self._run_and_signal(
                root, signal.SIGTERM, dump_body=descendant_dump,
            )
            self.assertEqual(rc, 143, stdout + stderr)
            self.assertIn("dump_started", events)
            self.assertIn("gzip_stopped", events)
            child_pid = int((root / "child.pid").read_text(encoding="utf-8").strip())
            deadline = time.monotonic() + 3.0
            try:
                while _pid_alive(child_pid) and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertFalse(_pid_alive(child_pid), f"descendant {child_pid} survived")
            finally:
                if _pid_alive(child_pid):
                    os.kill(child_pid, signal.SIGKILL)
            self.assertEqual((list(out_dir.iterdir()), list(tmp_dir.iterdir())), ([], []))

    def test_sigterm_kills_descendants_after_leader_exits(self) -> None:
        descendant_dump = (
            'printf "dump_started\\n" >> "$LOG_FILE"\n'
            'printf "partial SQL\\n"\n'
            '( trap "" TERM; exec sleep 30 ) &\n'
            'echo $! > "$CHILD_PID_FILE"\n'
            'trap "exit 143" TERM\n'
            ': > "$DUMP_READY"\n'
            'wait\n'
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            rc, stdout, stderr, events, out_dir, tmp_dir = self._run_and_signal(
                root, signal.SIGTERM, dump_body=descendant_dump,
            )
            self.assertEqual(rc, 143, stdout + stderr)
            self.assertIn("dump_started", events)
            self.assertIn("gzip_stopped", events)
            child_pid = int((root / "child.pid").read_text(encoding="utf-8").strip())
            deadline = time.monotonic() + 3.0
            try:
                while _pid_alive(child_pid) and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertFalse(_pid_alive(child_pid), f"descendant {child_pid} survived")
            finally:
                if _pid_alive(child_pid):
                    os.kill(child_pid, signal.SIGKILL)
            self.assertEqual((list(out_dir.iterdir()), list(tmp_dir.iterdir())), ([], []))

    def test_sigterm_stops_dump_group_while_waiting_for_gzip(self) -> None:
        # The wrapper exits normally. Its worker still holds the FIFO open.
        dump = (
            'trap "" TERM\n'
            "sleep 30 2>/dev/null &\n"
            'echo $! > "$CHILD_PID_FILE"\n'
            'echo $$ > "$DUMP_READY"\n'
        )
        gzip_stage = (
            'while [ ! -s "$DUMP_READY" ]; do sleep 0.02; done\n'
            'read -r leader < "$DUMP_READY"\n'
            'while kill -0 "$leader" 2>/dev/null; do sleep 0.02; done\n' + BLOCKING_GZIP
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            try:
                rc, stdout, stderr, events, out_dir, tmp_dir = self._run_and_signal(
                    root,
                    signal.SIGTERM,
                    dump_body=dump,
                    gzip_body=gzip_stage,
                )
                self.assertEqual(rc, 143, stdout + stderr)
                self.assertIn("gzip_stopped", events)
                self.assertEqual((list(out_dir.iterdir()), list(tmp_dir.iterdir())), ([], []))
                child = int((root / "child.pid").read_text(encoding="utf-8"))
                deadline = time.monotonic() + 1
                while _pid_alive(child) and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertFalse(_pid_alive(child), "dump worker survived cancellation")
            finally:
                if (root / "child.pid").exists():
                    child = int((root / "child.pid").read_text(encoding="utf-8"))
                    if _pid_alive(child):
                        os.kill(child, signal.SIGKILL)

    def test_sigterm_during_setsid_startup_does_not_hang(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            bin_dir, out_dir, tmp_dir = root / "bin", root / "out", root / "tmp"
            for d in (bin_dir, out_dir, tmp_dir):
                d.mkdir()
            log_file = root / "events.log"
            _write_stub(bin_dir, "setsid", 'printf "setsid_started\\n" >> "$LOG_FILE"\nexec sleep 30\n')
            _write_stub(bin_dir, "mysqldump", 'printf "SQL\\n"\nexit 0\n')
            _write_stub(bin_dir, "gzip", 'cat >/dev/null\nexit 0\n')
            env = {
                "HOME": str(root), "TMPDIR": str(tmp_dir), "PATH": f"{bin_dir}:/usr/bin:/bin",
                "LOG_FILE": str(log_file), "TERM_GRACE_SECONDS": "1",
            }
            proc = subprocess.Popen(
                [BASH, str(SCRIPT), str(out_dir / "backup.sql.gz"), "mysqldump", "myapp"],
                cwd=root, env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                deadline = time.monotonic() + 10.0
                while not log_file.exists() and time.monotonic() < deadline and proc.poll() is None:
                    time.sleep(0.02)
                self.assertTrue(log_file.exists(), "setsid stub did not start")
                os.kill(proc.pid, signal.SIGTERM)
                stdout, stderr = proc.communicate(timeout=5)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
            self.assertEqual(proc.returncode, 143, stdout + stderr)
            self.assertEqual((list(out_dir.iterdir()), list(tmp_dir.iterdir())), ([], []))

    @unittest.skipUnless(REAL_SETSID, "requires util-linux setsid")
    def test_sigterm_between_stage_launches_does_not_hang(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            bin_dir, out_dir, tmp_dir = root / "bin", root / "out", root / "tmp"
            for d in (bin_dir, out_dir, tmp_dir):
                d.mkdir()
            log_file = root / "events.log"
            first_done = root / "first_done"
            _write_stub(
                bin_dir,
                "setsid",
                'if [ ! -f "$FIRST_DONE" ]; then\n'
                '    : > "$FIRST_DONE"\n'
                f'    exec "{REAL_SETSID}" "$@"\n'
                'fi\n'
                'printf "second_setsid_started\\n" >> "$LOG_FILE"\n'
                'exec sleep 30\n',
            )
            _write_stub(bin_dir, "mysqldump", 'printf "SQL\\n"\nexit 0\n')
            _write_stub(bin_dir, "gzip", BLOCKING_GZIP)
            env = {
                "HOME": str(root), "TMPDIR": str(tmp_dir), "PATH": f"{bin_dir}:/usr/bin:/bin",
                "LOG_FILE": str(log_file), "FIRST_DONE": str(first_done),
                "GZIP_READY": str(root / "gzip_ready"), "TERM_GRACE_SECONDS": "1",
            }
            proc = subprocess.Popen(
                [BASH, str(SCRIPT), str(out_dir / "backup.sql.gz"), "mysqldump", "myapp"],
                cwd=root, env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                deadline = time.monotonic() + 10.0
                while not log_file.exists() and time.monotonic() < deadline and proc.poll() is None:
                    time.sleep(0.02)
                self.assertTrue(log_file.exists(), "second setsid stub did not start")
                os.kill(proc.pid, signal.SIGTERM)
                stdout, stderr = proc.communicate(timeout=5)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
            self.assertEqual(proc.returncode, 143, stdout + stderr)
            self.assertEqual((list(out_dir.iterdir()), list(tmp_dir.iterdir())), ([], []))

    def test_responsive_stages_do_not_wait_for_grace_period(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            started = time.monotonic()
            rc, stdout, stderr, events, out_dir, tmp_dir = self._run_and_signal(
                Path(tmpdir), signal.SIGTERM, term_grace="37",
            )
            elapsed = time.monotonic() - started
            self.assertEqual(rc, 143, stdout + stderr)
            self.assertLess(elapsed, 5.0, f"cleanup waited {elapsed:.1f}s for grace period")
            self.assertTrue({"dump_stopped", "gzip_stopped"}.issubset(events), events)
            self.assertEqual((list(out_dir.iterdir()), list(tmp_dir.iterdir())), ([], []))

    def test_valid_grace_periods_publish_dump(self) -> None:
        for term_grace in ("0008", str(2**63 - 1)):
            with self.subTest(term_grace=term_grace), tempfile.TemporaryDirectory() as tmpdir:
                root = Path(tmpdir)
                archive = root / "backup.sql.gz"
                _write_stub(root, "mysqldump", 'printf "SELECT 1;\\n"\n')
                env = {
                    "PATH": f"{root}:/usr/bin:/bin",
                    "TMPDIR": str(root),
                    "TERM_GRACE_SECONDS": term_grace,
                }
                proc = subprocess.run(
                    [BASH, str(SCRIPT), str(archive), "mysqldump", "myapp"],
                    cwd=root, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                    text=True, timeout=10,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(gzip.decompress(archive.read_bytes()), b"SELECT 1;\n")

    def test_rejects_grace_period_that_wraps_to_a_positive_integer(self) -> None:
        for term_grace in ("18446744073709551617", "00018446744073709551617"):
            with self.subTest(term_grace=term_grace), tempfile.TemporaryDirectory() as tmpdir:
                root = Path(tmpdir)
                archive = root / "backup.sql.gz"
                _write_stub(root, "mysqldump", 'printf "SELECT 1;\\n"\n')
                env = {
                    "PATH": f"{root}:/usr/bin:/bin",
                    "TMPDIR": str(root),
                    "TERM_GRACE_SECONDS": term_grace,
                }
                with self.assertRaises(subprocess.CalledProcessError) as raised:
                    subprocess.run(
                        [BASH, str(SCRIPT), str(archive), "mysqldump", "myapp"],
                        cwd=root, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                        text=True, check=True, timeout=10,
                    )
                self.assertEqual(raised.exception.returncode, 2, raised.exception.stderr)
                self.assertIn("TERM_GRACE_SECONDS must be a positive integer", raised.exception.stderr)
                self.assertFalse(archive.exists())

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


if __name__ == "__main__":
    unittest.main()
