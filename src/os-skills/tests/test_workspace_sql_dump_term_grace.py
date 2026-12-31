#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Validate TERM_GRACE_SECONDS handling in dump_sql_gzip.sh."""

from __future__ import annotations

import os
import shutil
import signal
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "system-admin"
    / "backup-restore"
    / "scripts"
    / "dump_sql_gzip.sh"
)
BASH = shutil.which("bash")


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
class DumpSqlGzipTermGraceTests(unittest.TestCase):
    def test_invalid_term_grace_is_rejected_before_work(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            output = Path(tmpdir) / "backup.sql.gz"
            for value in ("", "0", "-1", "abc"):
                with self.subTest(value=value):
                    env = dict(os.environ, TERM_GRACE_SECONDS=value)
                    result = subprocess.run(
                        [BASH, str(SCRIPT), str(output), "mysqldump", "myapp"],
                        cwd=tmpdir,
                        env=env,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertIn("TERM_GRACE_SECONDS", result.stderr)
                    self.assertFalse(output.exists())
                    self.assertEqual(list(Path(tmpdir).iterdir()), [])

    def test_leading_zero_grace_is_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            _write_stub(bin_dir, "mysqldump", "printf 'SQL\\n'\n")
            _write_stub(
                bin_dir,
                "gzip",
                'if [ "$1" = "-dc" ]; then exec cat "$3"; else exec cat; fi\n',
            )
            output = root / "backup.sql.gz"
            env = dict(os.environ, TERM_GRACE_SECONDS="08", PATH=f"{bin_dir}:/usr/bin:/bin")
            result = subprocess.run(
                [BASH, str(SCRIPT), str(output), "mysqldump", "myapp"],
                cwd=root,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertNotIn("value too great", result.stderr)
            self.assertTrue(output.exists())

    def _run_ignoring_dump(
        self, root: Path, grace: str | None
    ) -> tuple[int, float, int, str, list[Path], list[Path]]:
        bin_dir, out_dir, tmp_dir = root / "bin", root / "out", root / "tmp"
        for directory in (bin_dir, out_dir, tmp_dir):
            directory.mkdir()
        _write_stub(
            bin_dir,
            "mysqldump",
            'printf "SQL\\n"\n'
            'trap "" TERM\n'
            'sleep 30 &\n'
            'echo $! > "$CHILD_PID_FILE"\n'
            ': > "$DUMP_READY"\n'
            'wait\n',
        )
        _write_stub(
            bin_dir,
            "gzip",
            'if [ "$1" = "-dc" ]; then exec cat "$3"; else exec cat; fi\n',
        )
        env = {
            "HOME": str(root),
            "TMPDIR": str(tmp_dir),
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "CHILD_PID_FILE": str(root / "child.pid"),
            "DUMP_READY": str(root / "dump.ready"),
        }
        if grace is not None:
            env["TERM_GRACE_SECONDS"] = grace
        proc = subprocess.Popen(
            [BASH, str(SCRIPT), str(out_dir / "backup.sql.gz"), "mysqldump", "myapp"],
            cwd=root,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            ready = root / "dump.ready"
            deadline = time.monotonic() + 10.0
            while not ready.exists() and time.monotonic() < deadline and proc.poll() is None:
                time.sleep(0.02)
            self.assertTrue(ready.exists(), "mysqldump stub did not start")
            started = time.monotonic()
            os.kill(proc.pid, signal.SIGTERM)
            stdout, stderr = proc.communicate(timeout=15)
            elapsed = time.monotonic() - started
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        child_pid = int((root / "child.pid").read_text(encoding="utf-8").strip())
        return (
            proc.returncode,
            elapsed,
            child_pid,
            stdout + stderr,
            list(out_dir.iterdir()),
            list(tmp_dir.iterdir()),
        )

    def _assert_descendant_gone(self, child_pid: int) -> None:
        deadline = time.monotonic() + 3.0
        try:
            while _pid_alive(child_pid) and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertFalse(_pid_alive(child_pid), f"descendant {child_pid} survived")
        finally:
            if _pid_alive(child_pid):
                os.kill(child_pid, signal.SIGKILL)

    def test_grace_override_delays_kill_and_cleans_descendants(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            rc, elapsed, child_pid, output, out_files, tmp_files = self._run_ignoring_dump(
                Path(tmpdir), "1"
            )
            self.assertEqual(rc, 143, output)
            self.assertGreaterEqual(elapsed, 0.8, f"KILL fired after {elapsed:.2f}s, before grace")
            self.assertLess(elapsed, 5.0, f"cleanup waited {elapsed:.1f}s for a 1s grace")
            self.assertEqual((out_files, tmp_files), ([], []))
            self._assert_descendant_gone(child_pid)

    def test_default_grace_delays_kill(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            rc, elapsed, child_pid, output, out_files, tmp_files = self._run_ignoring_dump(
                Path(tmpdir), None
            )
            self.assertEqual(rc, 143, output)
            self.assertGreaterEqual(elapsed, 4.5, f"KILL fired after {elapsed:.2f}s, before 5s default")
            self.assertLess(elapsed, 12.0, f"cleanup waited {elapsed:.1f}s for the 5s default")
            self.assertEqual((out_files, tmp_files), ([], []))
            self._assert_descendant_gone(child_pid)


if __name__ == "__main__":
    unittest.main()
