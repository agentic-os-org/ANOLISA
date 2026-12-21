#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for PID-tracked service restart in install-qwenpaw setup.sh."""
import errno, os, signal, subprocess, sys, tempfile, time, unittest
from pathlib import Path
sys.dont_write_bytecode = True
SETUP_SCRIPT = Path(__file__).resolve().parents[1] / "ai" / "install-qwenpaw" / "scripts" / "setup.sh"
API_KEY = "sk" + "-fixture-token"
QWENPAW_DAEMON_STUB = '#!/bin/bash\nif [ "${1:-}" = "--version" ]; then echo "qwenpaw 0.1.0-stub"; exit 0; fi\npython3 -c \'import time; time.sleep(60)\' &\nchild=$!\ntrap \'kill "$child" 2>/dev/null || true; exit 0\' TERM INT\nwait "$child"\n'

def _write_exec(path, content):
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)
def _is_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except OSError as exc:
        return exc.errno != errno.ESRCH
def _wait_dead(pid, attempts=50):
    for _ in range(attempts):
        if not _is_alive(pid):
            return True
        time.sleep(0.02)
    return not _is_alive(pid)

@unittest.skipUnless(os.name == "posix", "POSIX process management is required")
class QwenPawPidManagementTestCase(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory(prefix="qwenpaw-pid-")
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name)
        self.home, self.stubs = self.root / "fixture home", self.root / "stub-bin"
        self.pid_file = self.home / ".qwenpaw" / "qwenpaw.pid"
        self.env = {"HOME": str(self.home), "PATH": f"{self.stubs}:/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8"}
        for path in (self.home, self.stubs):
            path.mkdir()
        self._pids, self._procs = [], []
        self.addCleanup(self._cleanup_processes)
        for name, body in (("uv", "#!/bin/bash\necho 'uv 0.6.0-stub'\n"), ("sleep", "#!/bin/bash\nexit 0\n"), ("curl", "#!/bin/bash\nprintf '200'\n"), ("qwenpaw", QWENPAW_DAEMON_STUB)):
            _write_exec(self.stubs / name, body)

    def _cleanup_processes(self):
        for proc in self._procs:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=5)
        for pid in self._pids:
            for sig in (signal.SIGTERM, signal.SIGKILL):
                if _is_alive(pid):
                    try:
                        os.kill(pid, sig)
                    except OSError:
                        break
                    _wait_dead(pid, 50 if sig == signal.SIGTERM else 10)

    def _spawn(self, argv):
        proc = subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=self.env)
        self._procs.append(proc)
        return proc

    def _run_setup(self):
        prev = self.pid_file.read_text(encoding="utf-8").strip() if (self.pid_file.is_file() and not self.pid_file.is_symlink()) else None
        res = subprocess.run(["bash", str(SETUP_SCRIPT), API_KEY, "ding-fixture-id", "ding-fixture-secret"], env=self.env, capture_output=True, text=True, timeout=30)
        raw = self.pid_file.read_text(encoding="utf-8").strip() if (self.pid_file.is_file() and not self.pid_file.is_symlink()) else ""
        if raw != prev and raw.isdigit() and int(raw) > 1 and int(raw) != os.getpid():
            self._pids.append(int(raw))
        return res
    def test_rerun_stops_only_tracked_pid_and_spares_unrelated_processes(self):
        first = self._run_setup()
        self.assertEqual(first.returncode, 0, msg=first.stdout + first.stderr)
        tracked_pid = int(self.pid_file.read_text(encoding="utf-8").strip())
        self.assertTrue(_is_alive(tracked_pid), "first setup run must leave tracked qwenpaw app process alive")
        external_app = self._spawn([str(self.stubs / "qwenpaw"), "app", "--port", "9090"])
        unrelated = self._spawn([sys.executable, "-c", "import time; time.sleep(60)", "qwenpaw app"])
        time.sleep(0.15)
        second = self._run_setup()
        self.assertEqual(second.returncode, 0, msg=second.stdout + second.stderr)
        self.assertTrue(_wait_dead(tracked_pid), "previously tracked installer PID should be stopped on rerun")
        self.assertIsNone(external_app.poll(), "externally launched qwenpaw app process must stay alive across reruns")
        self.assertIsNone(unrelated.poll(), "unrelated process containing qwenpaw app in arguments must stay alive")
        new_pid = int(self.pid_file.read_text(encoding="utf-8").strip())
        self.assertTrue(new_pid != tracked_pid and _is_alive(new_pid), "rerun must record and start a new tracked PID")
        log_path, external_log = self.home / ".qwenpaw" / "qwenpaw.log", self.root / "external-log.txt"
        log_path.unlink()
        external_log.write_text("KEEP\n", encoding="utf-8")
        log_path.symlink_to(external_log)
        self.assertNotEqual(self._run_setup().returncode, 0, "symlinked qwenpaw.log must fail preflight before stopping service")
        self.assertTrue(external_log.read_text(encoding="utf-8") == "KEEP\n" and _is_alive(new_pid))

    def test_reused_pid_with_unrelated_or_non_app_command_is_not_signaled(self):
        self.pid_file.parent.mkdir(parents=True, exist_ok=True)
        for label, argv in (("unrelated-arg", [sys.executable, "-c", "import time; time.sleep(60)", "qwenpaw app"]), ("non-app-subcommand", [str(self.stubs / "qwenpaw"), "channels", "list"])):
            with self.subTest(case=label):
                decoy = self._spawn(argv)
                time.sleep(0.1)
                self.pid_file.write_text(f"{decoy.pid}\n", encoding="utf-8")
                res = self._run_setup()
                self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
                self.assertIsNone(decoy.poll(), f"reused PID decoy ({label}) must not be signaled by setup rerun")
                self.assertNotEqual(int(self.pid_file.read_text(encoding="utf-8").strip()), decoy.pid)

    def test_malformed_stale_foreign_uid_and_protected_pid_records_are_ignored(self):
        self.pid_file.parent.mkdir(parents=True, exist_ok=True)
        exited = subprocess.Popen([sys.executable, "-c", "pass"])
        exited.wait(timeout=5)
        for bad_record in ("", "not-a-pid", "0", "-1", "1", str(os.getpid()), str(exited.pid)):
            with self.subTest(pid_record=bad_record):
                self.pid_file.write_text(bad_record + "\n", encoding="utf-8")
                res = self._run_setup()
                self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
                new_pid = int(self.pid_file.read_text(encoding="utf-8").strip())
                self.assertTrue(new_pid > 1 and new_pid != os.getpid(), "invalid or protected PID must be replaced safely")
        other_app = self._spawn([str(self.stubs / "qwenpaw"), "app", "--port", "9091"])
        time.sleep(0.1)
        self.pid_file.write_text(f"{other_app.pid}\n", encoding="utf-8")
        _write_exec(self.stubs / "ps", f"#!/bin/bash\nprintf '%s %s app --port 9091\\n' '{os.getuid() + 1}' '{self.stubs}/qwenpaw'\n")
        res = self._run_setup()
        self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
        self.assertIsNone(other_app.poll(), "process reported under a foreign UID must not be signaled on rerun")

if __name__ == "__main__":
    unittest.main()
