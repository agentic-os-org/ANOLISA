#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""POSIX signal cleanup regression tests for alinux-admin mdadm-config.sh."""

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

SCRIPT = Path(__file__).resolve().parents[1] / "system-admin/alinux-admin/scripts/mdadm-config.sh"
BASH = shutil.which("bash")
REAL_RM = shutil.which("rm") or "/bin/rm"
ORIGINAL = "MAILADDR ops@example.com\nARRAY /dev/md0 metadata=1.2 UUID=abc\n"
NEW_SCAN = "ARRAY /dev/md0 metadata=1.2 UUID=abc\nARRAY /dev/md1 metadata=1.2 UUID=def\n"


def _write_stub(bin_dir: Path, name: str, body: str) -> None:
    path = bin_dir / name
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write("#!/bin/sh\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _blocking_body(label: str, *, pre: str = "") -> str:
    return (
        f'printf "{label} %s\\n" "$*" >> "$LOG_FILE"\n{pre}'
        'sleep 30 >/dev/null 2>&1 &\nsp=$!\n'
        f'trap \'kill "$sp" 2>/dev/null || true; printf "{label}_stopped\\n" >> "$LOG_FILE"; exit 143\' TERM\n'
        ': > "$READY_FILE"\nwait "$sp"\n'
    )


@unittest.skipUnless(os.name == "posix" and BASH, "requires POSIX and Bash")
class MdadmConfigArgumentTests(unittest.TestCase):
    def test_rejects_missing_or_empty_config_path(self) -> None:
        for args in (
            ("--dry-run", "--config"),
            ("--dry-run", "--config", ""),
            ("--config", "", "--dry-run"),
            ("--config", ""),
        ):
            with self.subTest(args=args):
                result = subprocess.run(
                    [BASH, str(SCRIPT), *args],
                    # Block privileged commands if argument validation regresses.
                    env={"PATH": "/usr/bin:/bin", "SUDO": "false"},
                    capture_output=True, text=True, timeout=5,
                )

                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertEqual(result.stderr, "Missing config path\n")


@unittest.skipUnless(os.name == "posix" and BASH, "requires POSIX and Bash")
class MdadmConfigSignalCleanupTests(unittest.TestCase):
    """Verify HUP/INT/TERM stop active children, remove temp files, and keep signal status."""

    def _run_and_signal(
        self, root: Path, sig: signal.Signals, *, uid: int = 0,
        scan_output: str = NEW_SCAN, custom_stubs: dict[str, str] | None = None,
    ) -> tuple[int, str, str, list[str], Path, Path]:
        bin_dir, tmpdir, etc_dir = root / "bin", root / "tmp", root / "etc"
        for d in (bin_dir, tmpdir, etc_dir):
            d.mkdir(exist_ok=True)
        config, scan_file = etc_dir / "mdadm.conf", root / "scan.txt"
        config.write_text(ORIGINAL, encoding="utf-8")
        scan_file.write_text(scan_output, encoding="utf-8")
        log_file, ready = root / "events.log", root / "ready"
        _write_stub(bin_dir, "id", f'printf "%s\\n" "{uid}"\n')
        _write_stub(bin_dir, "mdadm", 'printf "mdadm %s\\n" "$*" >> "$LOG_FILE"\ncat "$SCAN_FILE"\n')
        _write_stub(bin_dir, "sudo", 'printf "sudo %s\\n" "$*" >> "$LOG_FILE"\nexec "$@"\n')
        _write_stub(bin_dir, "dracut", 'printf "dracut %s\\n" "$*" >> "$LOG_FILE"\nexit 0\n')
        for name, body in (custom_stubs or {}).items():
            _write_stub(bin_dir, name, body)
        env = {
            "HOME": str(root), "TMPDIR": str(tmpdir), "PATH": f"{bin_dir}:/usr/bin:/bin",
            "LOG_FILE": str(log_file), "READY_FILE": str(ready), "SCAN_FILE": str(scan_file),
            "LC_ALL": "C", "TERM": "dumb", "MDADM_TERM_GRACE_SECONDS": "1",
        }
        proc = subprocess.Popen(
            [BASH, str(SCRIPT), "--config", str(config)], cwd=root, env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 10.0
            while not ready.exists() and time.monotonic() < deadline and proc.poll() is None:
                time.sleep(0.02)
            self.assertTrue(ready.exists(), "stub never reached ready point")
            os.kill(proc.pid, sig)
            stdout, stderr = proc.communicate(timeout=10)
        finally:
            if proc.poll() is None:
                # A timeout must not strand the TERM-ignoring stub.
                os.killpg(proc.pid, signal.SIGKILL)
                proc.communicate(timeout=5)
        events = log_file.read_text(encoding="utf-8").splitlines() if log_file.exists() else []
        return proc.returncode, stdout, stderr, events, config, tmpdir

    def test_hup_int_term_stop_tee_before_cleanup_and_remove_temp_files(self) -> None:
        rm_stub = f'printf "rm %s\\n" "$*" >> "$LOG_FILE"\nexec "{REAL_RM}" "$@"\n'
        tee_stub = _blocking_body("tee", pre='printf partial > "$1"\n')
        for sig, expected_rc in ((signal.SIGHUP, 129), (signal.SIGINT, 130), (signal.SIGTERM, 143)):
            with self.subTest(signal=sig.name), tempfile.TemporaryDirectory() as tmp:
                rc, stdout, stderr, events, config, tmpdir = self._run_and_signal(
                    Path(tmp), sig, custom_stubs={"tee": tee_stub, "rm": rm_stub},
                )
                self.assertEqual(rc, expected_rc, stdout + stderr)
                self.assertEqual(stdout, "")
                self.assertIn("tee_stopped", events, events)
                first_rm = next(i for i, line in enumerate(events) if line.startswith("rm "))
                self.assertLess(events.index("tee_stopped"), first_rm, events)
                self.assertFalse(any(line.startswith("dracut ") for line in events), events)
                self.assertEqual(list(tmpdir.iterdir()), [])
                self.assertEqual(list(config.parent.glob(".mdadm.conf.tmp.*")), [])
                self.assertEqual(config.read_text(encoding="utf-8"), ORIGINAL)
                self.assertFalse((config.parent / "mdadm.conf.bak").exists())

    def test_sigterm_with_sudo_stops_tee_and_cleans_stage_via_sudo(self) -> None:
        tee_stub = _blocking_body("tee", pre='printf partial > "$1"\n')
        with tempfile.TemporaryDirectory() as tmp:
            rc, stdout, stderr, events, config, tmpdir = self._run_and_signal(
                Path(tmp), signal.SIGTERM, uid=1000, custom_stubs={"tee": tee_stub},
            )
            self.assertEqual(rc, 143, stdout + stderr)
            self.assertTrue(any(line.startswith("sudo kill -TERM ") for line in events), events)
            self.assertFalse(any(line.startswith("sudo kill -KILL ") for line in events), events)
            rm_idx = next(i for i, line in enumerate(events) if line.startswith("sudo rm -f -- "))
            self.assertLess(events.index("tee_stopped"), rm_idx, events)
            self.assertEqual(list(tmpdir.iterdir()), [])
            self.assertEqual(list(config.parent.glob(".mdadm.conf.tmp.*")), [])
            self.assertEqual(config.read_text(encoding="utf-8"), ORIGINAL)

    def test_stubborn_stage_is_reaped_before_cleanup(self) -> None:
        tee = (
            'printf partial > "$1"\n'
            "trap '' TERM\n"
            'printf "%s" "$$" > "$READY_FILE.pid"\n'
            ': > "$READY_FILE"\n'
            'exec sleep 30\n'
        )
        rm = (
            'if kill -0 "$(cat "$READY_FILE.pid")" 2>/dev/null; then\n'
            '  echo child_alive >> "$LOG_FILE"\n'
            'fi\n'
            f'exec "{REAL_RM}" "$@"\n'
        )
        for uid, sig in ((0, signal.SIGTERM), (1000, signal.SIGHUP)):
            with self.subTest(uid=uid, sig=sig), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                rc, out, err, events, config, tmpdir = self._run_and_signal(
                    root, sig, uid=uid, custom_stubs={"tee": tee, "rm": rm},
                )
                self.assertEqual(rc, 128 + sig, out + err)
                self.assertNotIn("child_alive", events)
                pid = int((root / "ready.pid").read_text())
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid, 0)
                if uid:
                    self.assertLess(events.index(f"sudo kill -TERM {pid}"),
                                    events.index(f"sudo kill -KILL {pid}"))
                self.assertEqual(list(tmpdir.iterdir()), [])
                self.assertEqual(list(config.parent.glob(".mdadm.conf.tmp.*")), [])
                self.assertEqual(config.read_text(encoding="utf-8"), ORIGINAL)
                self.assertFalse((config.parent / "mdadm.conf.bak").exists())
                self.assertFalse(any(line.startswith("dracut ") for line in events))

    def test_sigterm_during_backup_cp_cleans_up_without_replacing_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            backup = Path(tmp) / "etc" / "mdadm.conf.bak"
            backup.parent.mkdir()
            backup.write_bytes(b"# previous\n")
            partial = 'for dest do :; done\nprintf partial > "$dest"\n'
            rc, stdout, stderr, events, config, tmpdir = self._run_and_signal(
                Path(tmp),
                signal.SIGTERM,
                custom_stubs={"cp": _blocking_body("cp", pre=partial)},
            )
            self.assertEqual(backup.read_bytes(), b"# previous\n")
            self.assertEqual(set(config.parent.iterdir()), {config, backup})
            self.assertEqual(rc, 143, stdout + stderr)
            self.assertIn("cp_stopped", events, events)
            self.assertFalse(any(line.startswith("dracut ") for line in events), events)
            self.assertEqual(list(tmpdir.iterdir()), [])
            self.assertEqual(list(config.parent.glob(".mdadm.conf.tmp.*")), [])
            self.assertEqual(config.read_text(encoding="utf-8"), ORIGINAL)

    def test_sigterm_during_dracut_stops_dracut_and_preserves_signal_status(self) -> None:
        dracut_stub = _blocking_body("dracut")
        for label, scan in (("changed", NEW_SCAN), ("unchanged", "ARRAY /dev/md0 metadata=1.2 UUID=abc\n")):
            with self.subTest(scan=label), tempfile.TemporaryDirectory() as tmp:
                rc, stdout, stderr, events, config, tmpdir = self._run_and_signal(
                    Path(tmp), signal.SIGTERM, scan_output=scan, custom_stubs={"dracut": dracut_stub},
                )
                self.assertEqual(rc, 143, stdout + stderr)
                self.assertIn("dracut_stopped", events, events)
                self.assertEqual(list(tmpdir.iterdir()), [])
                self.assertEqual(list(config.parent.glob(".mdadm.conf.tmp.*")), [])


if __name__ == "__main__":
    unittest.main()
