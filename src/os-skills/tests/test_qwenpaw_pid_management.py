#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for PID-tracked service restart in install-qwenpaw setup.sh."""
import errno, os, re, signal, subprocess, sys, tempfile, time, unittest
from pathlib import Path
sys.dont_write_bytecode = True
SETUP_SCRIPT = Path(__file__).resolve().parents[1] / "ai" / "install-qwenpaw" / "scripts" / "setup.sh"
API_KEY = "sk" + "-fixture-token"
QWENPAW_DAEMON_STUB = '#!/bin/bash\nif [ "${1:-}" = "--version" ]; then echo "qwenpaw 0.1.0-stub"; exit 0; fi\npython3 -c \'import time; time.sleep(60)\' &\nchild=$!\ntrap \'kill "$child" 2>/dev/null || true; exit 0\' TERM INT\nwait "$child"\n'

def _load_is_qwenpaw_app():
    source = SETUP_SCRIPT.read_text(encoding="utf-8")
    match = re.search(r"OLD_QWENPAW_PID=\"\$\(python3 - \"\$PID_FILE\" \"\$\$\" \"\$PPID\" <<'PY'\n(.*?)\nPY\n\)\"", source, re.S)
    if match is None:
        raise AssertionError("Could not locate PID validation helper in setup.sh")
    helper_src = match.group(1).split("pid_path, excluded =", 1)[0]
    namespace = {}
    exec(compile(helper_src, str(SETUP_SCRIPT), "exec"), namespace)
    return namespace["_is_qwenpaw_app"]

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

    def test_pid_publication_failure_never_launches_an_untracked_app(self):
        workspace = self.pid_file.parent
        workspace.mkdir()
        log = workspace / "qwenpaw.log"
        _write_exec(
            self.stubs / "qwenpaw",
            """#!/bin/bash
if [[ $1 == --version ]]; then echo fixture; exit 0; fi
echo "$$" > "$HOME/$PID_FAULT.launched"
""",
        )
        _write_exec(
            self.stubs / "mktemp",
            """#!/bin/bash
if [[ "$*" == *".qwenpaw.pid."* ]]; then
    if [[ $PID_FAULT == create ]]; then exit 1; fi
    # A directory appears after preflight, making the actual rename fail.
    mkdir "$HOME/.qwenpaw/qwenpaw.pid" || exit 2
fi
command -p mktemp "$@"
""",
        )

        for fault in ("create", "rename"):
            with self.subTest(fault=fault):
                self.env["PID_FAULT"] = fault
                log.write_text("previous run\n", encoding="utf-8")
                result = self._run_setup()
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.pid_file.is_dir(), fault == "rename")
                self.assertFalse((self.home / f"{fault}.launched").exists())
                self.assertEqual(log.read_bytes(), b"previous run\n")
                self.assertEqual(list(workspace.glob(".qwenpaw.pid.*")), [])
                self.assertIn("qwenpaw.pid", result.stderr)
                self.assertNotIn("Traceback", result.stderr)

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

    def test_is_qwenpaw_app_rejects_bundled_stdin_and_value_flag_decoys(self):
        is_qwenpaw_app = _load_is_qwenpaw_app()
        script = str(self.stubs / "qwenpaw")
        decoy_argvs = [
            # Python bundled -c/-m, stdin -, and value-taking options
            ["python3", "-uc", "import time; time.sleep(60)", "qwenpaw", "app"],
            ["python3", "-uc", "qwenpaw", "app"],
            ["python3", "-Bc", "qwenpaw", "app"],
            ["python3", "-Oc", "qwenpaw", "app"],
            ["python3", "-Euc", "qwenpaw", "app"],
            ["python3", "-m", "qwenpaw", "app"],
            ["python3", "-um", "qwenpaw", "app"],
            ["python3", "-Bum", "qwenpaw", "app"],
            ["python3", "-", "qwenpaw", "app"],
            ["python3", "-W", "ignore", "-", "qwenpaw", "app"],
            ["python3", "-W", "qwenpaw", "app"],
            ["python3", "-uW", "qwenpaw", "app"],
            ["python3", "-X", "qwenpaw", "app"],
            ["python3", "-uX", "qwenpaw", "app"],
            ["python3", "-Q", "qwenpaw", "app"],
            ["python3", "--check-hash-based-pycs", "qwenpaw", "app"],
            ["python3", "--check-hash-based-pycs=always", script, "app"],
            ["python3", "-h", "qwenpaw", "app"],
            ["python3", "-?", "qwenpaw", "app"],
            ["python3", "-V", "qwenpaw", "app"],
            ["python3", "-z", "qwenpaw", "app"],
            ["python3", "-uV", "qwenpaw", "app"],
            # Shell bundled -c/-s/+c/+s, stdin -, non-exec -n/-D/+D, unknown long flags, and value-taking options
            ["sh", "-", "qwenpaw", "app"],
            ["bash", "-", "qwenpaw", "app"],
            ["sh", "-s", "qwenpaw", "app"],
            ["bash", "-es", "qwenpaw", "app"],
            ["sh", "-sc", "sleep 60", "qwenpaw", "app"],
            ["bash", "-ec", "sleep 60", "qwenpaw", "app"],
            ["bash", "+c", "qwenpaw", "app"],
            ["bash", "+s", "qwenpaw", "app"],
            ["bash", "+ec", "qwenpaw", "app"],
            ["bash", "+es", "qwenpaw", "app"],
            ["bash", "+s", "--", "qwenpaw", "app"],
            ["bash", "-s", "--", "qwenpaw", "app"],
            ["bash", "-n", "qwenpaw", "app"],
            ["bash", "-D", "qwenpaw", "app"],
            ["bash", "+D", "qwenpaw", "app"],
            ["bash", "-en", "qwenpaw", "app"],
            ["zsh", "-noerr_exit", "qwenpaw", "app"],
            ["bash", "--dump-strings", "qwenpaw", "app"],
            ["bash", "--pretty-print", "qwenpaw", "app"],
            ["bash", "--help", "qwenpaw", "app"],
            ["bash", "--version", "qwenpaw", "app"],
            ["bash", "-o", "qwenpaw", "app"],
            ["bash", "-eo", "qwenpaw", "app"],
            ["zsh", "-o", "qwenpaw", "app"],
            ["bash", "-o", "noexec", script, "app"],
            ["sh", "-o", "noexec", script, "app"],
            ["zsh", "-o", "noexec", script, "app"],
            ["zsh", "+o", "exec", script, "app"],
            ["zsh", "-o", "shinstdin", "qwenpaw", "app"],
            ["zsh", "-oshinstdin", "qwenpaw", "app"],
            ["zsh", "-o", "stdin", "qwenpaw", "app"],
            ["zsh", "-o", "SH_IN_STDIN", "qwenpaw", "app"],
            ["zsh", "+o", "no_shinstdin", "qwenpaw", "app"],
            ["zsh", "+ono_shinstdin", "qwenpaw", "app"],
            ["zsh", "-eoshinstdin", "qwenpaw", "app"],
            ["zsh", "+eo", "nostdin", "qwenpaw", "app"],
            ["bash", "-O", "qwenpaw", "app"],
            ["bash", "-eO", "qwenpaw", "app"],
            ["bash", "+O", "qwenpaw", "app"],
            ["bash", "+o", "qwenpaw", "app"],
            ["bash", "-oO", "errexit", "qwenpaw", "app"],
            ["bash", "-os", "errexit", "qwenpaw", "app"],
            ["bash", "--init-file", "qwenpaw", "app"],
            ["bash", "--rcfile", "qwenpaw", "app"],
            ["bash", "--init-file=qwenpaw", "app"],
            ["bash", "--rcfile=qwenpaw", "app"],
            ["bash", "--", "-c", "qwenpaw", "app"],
            # env value-taking options and split-string
            ["env", "-u", "qwenpaw", "app"],
            ["env", "-iu", "qwenpaw", "app"],
            ["env", "-uFOO", "sleep", "qwenpaw", "app"],
            ["env", "--unset", "qwenpaw", "app"],
            ["env", "--unset=qwenpaw", "app"],
            ["env", "-C", "qwenpaw", "app"],
            ["env", "--chdir", "qwenpaw", "app"],
            ["env", "--chdir=qwenpaw", "app"],
            ["env", "-a", "qwenpaw", "app"],
            ["env", "--argv0", "qwenpaw", "app"],
            ["env", "--argv0=qwenpaw", "app"],
            ["env", "--env0-from", "qwenpaw", "app"],
            ["env", "-S", "echo hi", "qwenpaw", "app"],
            ["env", "-iS", "echo hi", "qwenpaw", "app"],
            ["env", "--split-string", "echo hi", "qwenpaw", "app"],
            ["env", "--split-string=echo hi", "qwenpaw", "app"],
            ["env", "--u", "qwenpaw", "app"],
            ["env", "--uns=FOO", "sleep", "qwenpaw", "app"],
            ["env", "--ch", "/tmp", "qwenpaw", "app"],
            ["env", "--arg", "x", "qwenpaw", "app"],
            ["env", "--env", "x", "qwenpaw", "app"],
            ["env", "--s=echo", "qwenpaw", "app"],
            ["env", "--split", "echo", "qwenpaw", "app"],
            ["env", "--help", "qwenpaw", "app"],
            ["env", "--version", "qwenpaw", "app"],
            ["env", "--unknown", "qwenpaw", "app"],
            ["env", "--", "-u", "qwenpaw", "app"],
            ["env", "--", "=FOO", script, "app"],
        ]
        for argv in decoy_argvs:
            args_str = " ".join(argv)
            with self.subTest(mode="proc", argv=argv):
                self.assertFalse(is_qwenpaw_app(args_str, argv), f"/proc mode falsely matched {argv!r}")
            with self.subTest(mode="ps", args_str=args_str):
                self.assertFalse(is_qwenpaw_app(args_str, None), f"ps mode falsely matched {args_str!r}")

    def test_is_qwenpaw_app_accepts_valid_invocations_and_flags(self):
        is_qwenpaw_app = _load_is_qwenpaw_app()
        script = str(self.stubs / "qwenpaw")
        valid_argvs = [
            ["qwenpaw", "app"],
            ["qwenpaw", "app", "--host", "0.0.0.0", "--port", "8088"],
            [script, "app"],
            ["nohup", script, "app"],
            ["nohup", "--", script, "app"],
            ["python3", "-u", script, "app"],
            ["python3", "-BuO", script, "app"],
            ["python3", "-bBdEiIOPqsSuvxt", script, "app"],
            ["python3", "-Walways", script, "app"],
            ["python3", "-Wonce", script, "app"],
            ["python3", "-W", "ignore", script, "app"],
            ["python3", "-uW", "ignore", script, "app"],
            ["python3", "-uWignore", script, "app"],
            ["python3", "-X", "dev", script, "app"],
            ["python3", "-Xutf8", script, "app"],
            ["python3", "--check-hash-based-pycs", "always", script, "app"],
            ["python3", "-u", "--", script, "app"],
            ["bash", "-e", script, "app"],
            ["bash", "-eo", "pipefail", script, "app"],
            ["bash", "-O", "extglob", script, "app"],
            ["bash", "+O", "extglob", script, "app"],
            ["bash", "+o", "errexit", script, "app"],
            ["bash", "-o", "errexit", "-O", "extglob", script, "app"],
            ["bash", "--noprofile", "--norc", script, "app"],
            ["bash", "--login", "--posix", "--restricted", "--verbose", "--noediting", "--debug", "--debugger", script, "app"],
            ["bash", "--init-file", "/tmp/rc", script, "app"],
            ["bash", "--init-file=/tmp/rc", script, "app"],
            ["bash", "--rcfile", "/tmp/rc", script, "app"],
            ["bash", "--rcfile=/tmp/rc", script, "app"],
            ["zsh", "--no-rcs", script, "app"],
            ["zsh", "-O", script, "app"],
            ["zsh", "+O", script, "app"],
            ["zsh", "-oerr_exit", script, "app"],
            ["zsh", "-eoerr_exit", script, "app"],
            ["zsh", "+oerr_exit", script, "app"],
            ["zsh", "-onoclobber", script, "app"],
            ["zsh", "-oshwordsplit", script, "app"],
            ["zsh", "-o", "err_exit", script, "app"],
            ["zsh", "-o", "no_shinstdin", script, "app"],
            ["zsh", "+o", "shinstdin", script, "app"],
            ["bash", "+o", "noexec", script, "app"],
            ["env", "-", script, "app"],
            ["env", "--ignore-environment", script, "app"],
            ["env", "--null", "--debug", "--list-signal-handling", script, "app"],
            ["env", "--block-signal", "--default-signal", "--ignore-signal", script, "app"],
            ["env", "--block-signal=INT", "--default-signal=PIPE", "--ignore-signal=HUP", script, "app"],
            ["env", "FOO=1", script, "app"],
            ["env", "--", "FOO=1", script, "app"],
            ["env", "--", "FOO=1", "BAR=2", script, "app"],
            ["env", "-i", "--", "FOO=1", "python3", "-u", script, "app"],
            ["env", "-u", "FOO", script, "app"],
            ["env", "-uFOO", script, "app"],
            ["env", "-iu", "FOO", script, "app"],
            ["env", "--unset", "FOO", script, "app"],
            ["env", "--unset=FOO", script, "app"],
            ["env", "-C", "/tmp", script, "app"],
            ["env", "-C/tmp", script, "app"],
            ["env", "--chdir", "/tmp", script, "app"],
            ["env", "--chdir=/tmp", script, "app"],
            ["env", "-a", "qp", script, "app"],
            ["env", "--argv0=qp", script, "app"],
            ["env", "-i", "--", script, "app"],
            ["env", "FOO=1", "python3", "-u", script, "app"],
        ]
        for argv in valid_argvs:
            args_str = " ".join(argv)
            with self.subTest(mode="proc", argv=argv):
                self.assertTrue(is_qwenpaw_app(args_str, argv), f"/proc mode failed to match {argv!r}")
            with self.subTest(mode="ps", args_str=args_str):
                self.assertTrue(is_qwenpaw_app(args_str, None), f"ps mode failed to match {args_str!r}")

    def test_rerun_spares_bundled_python_and_shell_stdin_decoys(self):
        self.pid_file.parent.mkdir(parents=True, exist_ok=True)
        py_sleep = f"{sys.executable} -c 'import time; time.sleep(60)'"
        for label, argv, payload in (
            ("python-bundled-uc", [sys.executable, "-uc", "import time; time.sleep(60)", "qwenpaw", "app"], None),
            ("bash-bundled-es", ["bash", "-es", "qwenpaw", "app"], f"trap 'kill $child 2>/dev/null || true; exit 0' TERM INT\n{py_sleep} &\nchild=$!\nwait $child\n".encode()),
            ("sh-stdin-s", ["sh", "-s", "qwenpaw", "app"], f"trap 'kill $child 2>/dev/null || true; exit 0' TERM INT\n{py_sleep} &\nchild=$!\nwait $child\n".encode()),
            ("python-stdin-dash", [sys.executable, "-", "qwenpaw", "app"], b"import time\ntime.sleep(60)\n"),
        ):
            with self.subTest(case=label):
                proc = subprocess.Popen(argv, stdin=subprocess.PIPE if payload is not None else None, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=self.env)
                self._procs.append(proc)
                if payload is not None:
                    proc.stdin.write(payload)
                    proc.stdin.close()
                time.sleep(0.1)
                self.assertIsNone(proc.poll(), f"decoy fixture ({label}) exited before setup rerun")
                self.pid_file.write_text(f"{proc.pid}\n", encoding="utf-8")
                res = self._run_setup()
                self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
                self.assertIsNone(proc.poll(), f"decoy process ({label}) must not be signaled on rerun")

if __name__ == "__main__":
    unittest.main()
