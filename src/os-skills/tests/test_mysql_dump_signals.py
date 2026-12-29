#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Signal cleanup and footer verification tests for mysql_dump.sh."""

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

SCRIPT = Path(__file__).resolve().parents[1] / "devops/mysql-admin/scripts/mysql_dump.sh"
BASH = shutil.which("bash")

BLOCKING_DUMP = (
    'printf "mysqldump_start\\n" >> "$LOG_FILE"\n'
    'printf "INSERT INTO items VALUES (42);\\n"\n'
    'sleep 30 >/dev/null 2>&1 &\n'
    'sleep_pid=$!\n'
    'trap \'kill "$sleep_pid" 2>/dev/null || true; '
    'printf "mysqldump_stopped\\n" >> "$LOG_FILE"; exit 143\' TERM\n'
    ': > "$READY_FILE"\n'
    'wait "$sleep_pid"\n'
)

DELAYED_TERM_DUMP = (
    'printf "mysqldump_start\\n" >> "$LOG_FILE"\n'
    'printf "INSERT INTO items VALUES (42);\\n"\n'
    'sleep 30 >/dev/null 2>&1 &\n'
    'sleep_pid=$!\n'
    'on_term() {\n'
    '    kill "$sleep_pid" 2>/dev/null || true\n'
    '    : > "$TERM_SEEN_FILE"\n'
    '    while [ ! -f "$CONTINUE_FILE" ]; do sleep 0.02; done\n'
    '    printf "mysqldump_exiting\\n" >> "$LOG_FILE"\n'
    '    exit 143\n'
    '}\n'
    'trap on_term TERM\n'
    ': > "$READY_FILE"\n'
    'wait "$sleep_pid"\n'
)


def _write_stub(bin_dir: Path, name: str, body: str) -> None:
    path = bin_dir / name
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _wait_for(path: Path, proc: subprocess.Popen[str], timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while not path.exists() and time.monotonic() < deadline and proc.poll() is None:
        time.sleep(0.02)
    return path.exists()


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
class MysqlDumpSignalCleanupTests(unittest.TestCase):
    """Verify HUP/INT/TERM stop mysqldump, clean staged files, and keep signal status."""

    def _start_dump(
        self, root: Path, out_dir: Path, *args: str, dump_body: str = BLOCKING_DUMP
    ) -> tuple[subprocess.Popen[str], dict[str, Path]]:
        bin_dir = root / "bin"
        bin_dir.mkdir(exist_ok=True)
        paths = {k: root / k for k in ("events.log", "ready", "term_seen", "continue", "child.pid")}
        _write_stub(bin_dir, "mysqldump", dump_body)
        env = {
            "HOME": str(root), "PATH": f"{bin_dir}:/usr/bin:/bin",
            "LOG_FILE": str(paths["events.log"]), "READY_FILE": str(paths["ready"]),
            "TERM_SEEN_FILE": str(paths["term_seen"]), "CONTINUE_FILE": str(paths["continue"]),
            "CHILD_PID_FILE": str(paths["child.pid"]), "TERM_GRACE_SECONDS": "1",
        }
        proc = subprocess.Popen(
            [BASH, str(SCRIPT), *args], cwd=out_dir, env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        return proc, paths

    def test_hup_int_term_stop_mysqldump_clean_staged_file_and_keep_status(self) -> None:
        for sig, expected_rc in ((signal.SIGHUP, 129), (signal.SIGINT, 130), (signal.SIGTERM, 143)):
            with self.subTest(signal=sig.name), tempfile.TemporaryDirectory() as tmpdir:
                root, out_dir = Path(tmpdir), Path(tmpdir) / "dumps"
                out_dir.mkdir()
                proc, paths = self._start_dump(root, out_dir, "gtid", "sales")
                try:
                    self.assertTrue(_wait_for(paths["ready"], proc), "mysqldump stub did not start")
                    os.kill(proc.pid, sig)
                    stdout, stderr = proc.communicate(timeout=10)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=5)
                events = paths["events.log"].read_text(encoding="utf-8").splitlines()
                self.assertEqual(proc.returncode, expected_rc, stdout + stderr)
                self.assertEqual(stdout, "")
                self.assertEqual(events, ["mysqldump_start", "mysqldump_stopped"])
                self.assertEqual(list(out_dir.iterdir()), [])

    def test_sigterm_preserves_existing_dump_across_modes(self) -> None:
        cases = (("gtid", "sales"), ("--defaults-extra-file=/etc/mysql/extra.cnf", "filepos", "sales reports"))
        for cli_args in cases:
            with self.subTest(args=cli_args), tempfile.TemporaryDirectory() as tmpdir:
                root, out_dir = Path(tmpdir), Path(tmpdir) / "dumps"
                out_dir.mkdir()
                existing = out_dir / "dump_2026-01-01_sales_gtid_existing.sql"
                existing.write_bytes(b"known good")
                proc, paths = self._start_dump(root, out_dir, *cli_args)
                try:
                    self.assertTrue(_wait_for(paths["ready"], proc), "mysqldump stub did not start")
                    os.kill(proc.pid, signal.SIGTERM)
                    stdout, stderr = proc.communicate(timeout=10)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=5)
                self.assertEqual(proc.returncode, 143, stdout + stderr)
                self.assertEqual(stdout, "")
                self.assertEqual(list(out_dir.iterdir()), [existing])
                self.assertEqual(existing.read_bytes(), b"known good")

    def test_duplicate_signal_waits_for_mysqldump_before_removing_staged_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root, out_dir = Path(tmpdir), Path(tmpdir) / "dumps"
            out_dir.mkdir()
            proc, paths = self._start_dump(root, out_dir, "filepos", "orders", dump_body=DELAYED_TERM_DUMP)
            try:
                self.assertTrue(_wait_for(paths["ready"], proc), "mysqldump stub did not start")
                os.kill(proc.pid, signal.SIGTERM)
                self.assertTrue(_wait_for(paths["term_seen"], proc), "mysqldump did not receive SIGTERM")
                staged = [p.name for p in out_dir.iterdir()]
                self.assertEqual(len(staged), 1, staged)
                self.assertTrue(staged[0].startswith(".mysqldump."), staged)
                os.kill(proc.pid, signal.SIGTERM)
                os.kill(proc.pid, signal.SIGINT)
                time.sleep(0.05)
                self.assertIsNone(proc.poll(), "script exited before mysqldump was reaped")
                paths["continue"].write_text("go\n", encoding="utf-8")
                stdout, stderr = proc.communicate(timeout=10)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
            events = paths["events.log"].read_text(encoding="utf-8").splitlines()
            self.assertEqual(proc.returncode, 143, stdout + stderr)
            self.assertEqual(stdout, "")
            self.assertEqual(events, ["mysqldump_start", "mysqldump_exiting"])
            self.assertEqual(list(out_dir.iterdir()), [])

    def test_sigterm_kills_descendants_after_leader_exits(self) -> None:
        descendant_dump = (
            'printf "mysqldump_start\\n" >> "$LOG_FILE"\n'
            'printf "INSERT INTO items VALUES (42);\\n"\n'
            '( trap "" TERM; exec sleep 30 ) &\n'
            'echo $! > "$CHILD_PID_FILE"\n'
            'trap "exit 143" TERM\n'
            ': > "$READY_FILE"\n'
            'wait\n'
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            root, out_dir = Path(tmpdir), Path(tmpdir) / "dumps"
            out_dir.mkdir()
            proc, paths = self._start_dump(root, out_dir, "gtid", "sales", dump_body=descendant_dump)
            try:
                self.assertTrue(_wait_for(paths["ready"], proc), "mysqldump stub did not start")
                os.kill(proc.pid, signal.SIGTERM)
                stdout, stderr = proc.communicate(timeout=10)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
            events = paths["events.log"].read_text(encoding="utf-8").splitlines()
            self.assertEqual(proc.returncode, 143, stdout + stderr)
            self.assertEqual(stdout, "")
            self.assertEqual(events, ["mysqldump_start"])
            child_pid = int(paths["child.pid"].read_text(encoding="utf-8").strip())
            deadline = time.monotonic() + 3.0
            try:
                while _pid_alive(child_pid) and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertFalse(_pid_alive(child_pid), f"descendant {child_pid} survived")
            finally:
                if _pid_alive(child_pid):
                    os.kill(child_pid, signal.SIGKILL)
            self.assertEqual(list(out_dir.iterdir()), [])


@unittest.skipUnless(os.name == "posix" and BASH, "requires POSIX and Bash")
class MysqlDumpFooterTests(unittest.TestCase):
    def test_publish_requires_verified_completion_footer(self) -> None:
        footer = "-- Dump completed on 2026-01-01"
        completed_dump = f"{footer}\n"
        cases = (
            ("valid footer", completed_dump, 0, 0),
            ("footer without trailing newline", footer, 0, 0),
            ("footer read fails", completed_dump, 1, 1),
            ("SQL after footer", completed_dump + "INSERT INTO items VALUES (42);\n", 0, 1),
        )
        for case, dump_text, tail_status, expected_rc in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmpdir:
                root = Path(tmpdir)
                bin_dir, out_dir = root / "bin", root / "dumps"
                bin_dir.mkdir()
                out_dir.mkdir()
                _write_stub(bin_dir, "mysqldump", 'printf "%s" "$DUMP_TEXT"\n')
                _write_stub(bin_dir, "tail", f'/usr/bin/tail "$@" && exit {tail_status}\n')

                result = subprocess.run(
                    [BASH, str(SCRIPT), "gtid", "sales"], cwd=out_dir,
                    env={"PATH": f"{bin_dir}:/usr/bin:/bin", "DUMP_TEXT": dump_text},
                    capture_output=True, text=True, timeout=10,
                )

                if expected_rc == 0:
                    result.check_returncode()
                    published = out_dir / result.stdout.strip()
                    self.assertEqual(list(out_dir.iterdir()), [published])
                    self.assertEqual(published.read_bytes(), dump_text.encode("utf-8"))
                else:
                    with self.assertRaises(subprocess.CalledProcessError) as failure:
                        result.check_returncode()
                    self.assertEqual(failure.exception.returncode, expected_rc)
                    self.assertEqual(result.stdout, "")
                    self.assertEqual(result.stderr, "mysql_dump: missing completion footer\n")
                    self.assertEqual(list(out_dir.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
