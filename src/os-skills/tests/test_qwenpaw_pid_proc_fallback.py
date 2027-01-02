#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for /proc fallback when ps fails in install-qwenpaw setup.sh."""

import errno
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

SETUP_SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "install-qwenpaw"
    / "scripts"
    / "setup.sh"
)
API_KEY = "sk" + "-fixture-token"
QWENPAW_DAEMON_STUB = (
    "#!/bin/bash\n"
    'if [ "${1:-}" = "--version" ]; then echo "qwenpaw 0.1.0-stub"; exit 0; fi\n'
    "python3 -c 'import time; time.sleep(60)' &\n"
    "child=$!\n"
    'trap \'kill "$child" 2>/dev/null || true; exit 0\' TERM INT\n'
    'wait "$child"\n'
)


def _load_pid_helpers():
    source = SETUP_SCRIPT.read_text(encoding="utf-8")
    match = re.search(
        r'OLD_QWENPAW_PID="\$\(python3 - "\$PID_FILE" "\$\$" "\$PPID" <<\'PY\'\n(.*?)\nPY\n\)"',
        source,
        re.S,
    )
    if match is None:
        raise AssertionError("Could not locate PID validation helper in setup.sh")
    helper_src = match.group(1).split("pid_path, excluded =", 1)[0]
    namespace = {}
    exec(compile(helper_src, str(SETUP_SCRIPT), "exec"), namespace)
    return namespace["_read_process_info"], namespace["_is_qwenpaw_app"]


def _write_exec(path, content):
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


def _is_alive(pid):
    try:
        os.kill(pid, 0)
    except OSError as exc:
        return exc.errno != errno.ESRCH
    try:
        stat_text = (Path("/proc") / str(pid) / "stat").read_text(encoding="utf-8")
        rparen = stat_text.rfind(")")
        if rparen != -1:
            fields = stat_text[rparen + 2 :].split()
            if fields and fields[0] == "Z":
                return False
    except OSError:
        pass
    return True


def _wait_dead(pid, attempts=50):
    for _ in range(attempts):
        if not _is_alive(pid):
            return True
        time.sleep(0.02)
    return not _is_alive(pid)


class QwenPawProcFallbackUnitTest(unittest.TestCase):
    def setUp(self):
        self.read_process_info, self.is_qwenpaw_app = _load_pid_helpers()
        fixture = tempfile.TemporaryDirectory(prefix="qwenpaw-proc-unit-")
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name)
        self.proc_root = self.root / "proc"
        self.proc_root.mkdir()

    def _create_proc_entry(self, pid, argv):
        proc_dir = self.proc_root / str(pid)
        proc_dir.mkdir(parents=True, exist_ok=True)
        payload = b"\x00".join(arg.encode("utf-8") for arg in argv) + b"\x00"
        (proc_dir / "cmdline").write_bytes(payload)
        return proc_dir

    def _run_with_fake_ps(self, pid, completed_or_exc):
        original_path = Path

        def fake_path(*args, **kwargs):
            if args == ("/proc",):
                return self.proc_root
            return original_path(*args, **kwargs)

        if isinstance(completed_or_exc, BaseException):
            run_mock = mock.patch("subprocess.run", side_effect=completed_or_exc)
        else:
            run_mock = mock.patch("subprocess.run", return_value=completed_or_exc)

        with run_mock, mock.patch.dict(
            self.read_process_info.__globals__, {"Path": fake_path}
        ):
            return self.read_process_info(pid)

    def test_falls_back_to_proc_when_ps_exits_nonzero(self):
        argv = ["/opt/my qwenpaw/qwenpaw", "app", "--host", "0.0.0.0", "--port", "8088"]
        proc_dir = self._create_proc_entry(4242, argv)
        failed_ps = subprocess.CompletedProcess(
            args=["ps"], returncode=1, stdout="", stderr=""
        )

        info = self._run_with_fake_ps(4242, failed_ps)
        self.assertIsNotNone(info)
        uid, args_str, parsed_argv = info
        self.assertEqual(uid, proc_dir.stat().st_uid)
        self.assertEqual(args_str, " ".join(argv))
        self.assertEqual(parsed_argv, argv)
        self.assertTrue(self.is_qwenpaw_app(args_str, parsed_argv))

    def test_falls_back_to_proc_when_ps_output_is_unparseable(self):
        argv = ["/usr/local/bin/qwenpaw", "app"]
        proc_dir = self._create_proc_entry(4243, argv)
        for stdout in ("", "   \n", "PID USER TIME COMMAND\n4243 root 0:00 qwenpaw\n", "1000\n"):
            with self.subTest(stdout=stdout):
                bad_ps = subprocess.CompletedProcess(
                    args=["ps"], returncode=0, stdout=stdout, stderr=""
                )
                info = self._run_with_fake_ps(4243, bad_ps)
                self.assertEqual(
                    info, (proc_dir.stat().st_uid, " ".join(argv), argv)
                )

    def test_falls_back_to_proc_when_ps_binary_is_missing(self):
        argv = ["qwenpaw", "app", "--port", "8088"]
        proc_dir = self._create_proc_entry(4244, argv)

        info = self._run_with_fake_ps(4244, FileNotFoundError("ps"))
        self.assertEqual(info, (proc_dir.stat().st_uid, " ".join(argv), argv))

    def test_returns_none_when_ps_fails_and_proc_entry_is_missing(self):
        failed_ps = subprocess.CompletedProcess(
            args=["ps"], returncode=1, stdout="", stderr=""
        )
        self.assertIsNone(self._run_with_fake_ps(999999, failed_ps))

    def test_returns_none_when_proc_cmdline_is_empty(self):
        proc_dir = self.proc_root / "4245"
        proc_dir.mkdir()
        (proc_dir / "cmdline").write_bytes(b"\x00\x00")
        failed_ps = subprocess.CompletedProcess(
            args=["ps"], returncode=1, stdout="", stderr=""
        )
        self.assertIsNone(self._run_with_fake_ps(4245, failed_ps))

    def test_prefers_valid_ps_output_over_proc(self):
        self._create_proc_entry(4246, ["qwenpaw", "app"])
        foreign_uid = os.getuid() + 1 if hasattr(os, "getuid") else 1001
        ok_ps = subprocess.CompletedProcess(
            args=["ps"],
            returncode=0,
            stdout="%d /usr/bin/qwenpaw app --port 8088\n" % foreign_uid,
            stderr="",
        )
        info = self._run_with_fake_ps(4246, ok_ps)
        self.assertEqual(info, (foreign_uid, "/usr/bin/qwenpaw app --port 8088", None))


@unittest.skipUnless(
    os.name == "posix" and Path("/proc").is_dir(),
    "POSIX host with /proc is required for end-to-end /proc fallback test",
)
class QwenPawProcFallbackE2ETest(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory(prefix="qwenpaw-proc-e2e-")
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name)
        self.home = self.root / "fixture home"
        self.stubs = self.root / "stub-bin"
        self.pid_file = self.home / ".qwenpaw" / "qwenpaw.pid"
        self.env = {
            "HOME": str(self.home),
            "PATH": "%s:/usr/local/bin:/usr/bin:/bin" % self.stubs,
            "LANG": "C.UTF-8",
        }
        self.home.mkdir()
        self.stubs.mkdir()
        self._pids = []
        self._procs = []
        self.addCleanup(self._cleanup_processes)
        for name, body in (
            ("uv", "#!/bin/bash\necho 'uv 0.6.0-stub'\n"),
            ("sleep", "#!/bin/bash\nexit 0\n"),
            ("curl", "#!/bin/bash\nprintf '200'\n"),
            ("ps", "#!/bin/bash\nexit 1\n"),
            ("qwenpaw", QWENPAW_DAEMON_STUB),
        ):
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

    def _run_setup(self):
        prev = (
            self.pid_file.read_text(encoding="utf-8").strip()
            if (self.pid_file.is_file() and not self.pid_file.is_symlink())
            else None
        )
        res = subprocess.run(
            ["bash", str(SETUP_SCRIPT), API_KEY, "ding-fixture-id", "ding-fixture-secret"],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        raw = (
            self.pid_file.read_text(encoding="utf-8").strip()
            if (self.pid_file.is_file() and not self.pid_file.is_symlink())
            else ""
        )
        if raw != prev and raw.isdigit() and int(raw) > 1 and int(raw) != os.getpid():
            self._pids.append(int(raw))
        return res

    def test_rerun_stops_tracked_pid_via_proc_when_ps_exits_nonzero(self):
        first = self._run_setup()
        self.assertEqual(first.returncode, 0, msg=first.stdout + first.stderr)
        tracked_pid = int(self.pid_file.read_text(encoding="utf-8").strip())
        self.assertTrue(_is_alive(tracked_pid))

        unrelated = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)", "qwenpaw app"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=self.env,
        )
        self._procs.append(unrelated)
        time.sleep(0.15)

        second = self._run_setup()
        self.assertEqual(second.returncode, 0, msg=second.stdout + second.stderr)
        self.assertTrue(
            _wait_dead(tracked_pid),
            "tracked qwenpaw app process should be stopped via /proc when ps fails",
        )
        self.assertIsNone(unrelated.poll(), "unrelated process must stay alive")


if __name__ == "__main__":
    unittest.main(verbosity=2)
