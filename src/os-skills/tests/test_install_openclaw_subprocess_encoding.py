# SPDX-License-Identifier: Apache-2.0
"""Regression tests for non-UTF-8 subprocess output decoding in install_openclaw.py.

`run_command(..., capture_output=True)`, `command_output()`, and `process_command()`
capture stdout and stderr from external helper binaries (`ps`, `fuser`, `lsof`,
`journalctl`, and `openclaw` gateway status/smoke checks). When any captured child
emits raw non-UTF-8 bytes such as `b"\\xff\\xfe"`, `subprocess.run(..., text=True)`
without `errors="replace"` raises an unhandled `UnicodeDecodeError` traceback and
aborts port cleanup or diagnostic output. These tests execute real 0755 stub scripts
emitting invalid UTF-8 bytes on stdout and stderr across all captured helpers, while
verifying that uncaptured `run_command(..., capture_output=False)` keeps `text=False`,
`encoding=None`, and `errors=None` so inherited stdio is never wrapped in text mode.
"""

import contextlib
import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-openclaw/scripts/install_openclaw.py"


def _load_installer():
    spec = importlib.util.spec_from_file_location("install_openclaw_subprocess_encoding", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@unittest.skipUnless(os.name == "posix", "POSIX executable stubs are required")
class OpenClawSubprocessEncodingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.installer = _load_installer()

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="openclaw-subproc-utf8-")
        self.addCleanup(self.tmp.cleanup)
        self.bin_dir = Path(self.tmp.name) / "bin"
        self.bin_dir.mkdir()

    def _write_stub(self, name: str, body: str) -> Path:
        stub = self.bin_dir / name
        stub.write_text("#!/bin/sh\n" + body, encoding="utf-8")
        stub.chmod(0o755)
        return stub

    def _make_args(self) -> SimpleNamespace:
        return SimpleNamespace(
            dry_run=False,
            gateway_port=18789,
            gateway_ready_timeout=0,
            gateway_status_timeout=5,
            config=str(Path(self.tmp.name) / "openclaw.json"),
            gateway_log=str(Path(self.tmp.name) / "gateway.log"),
        )

    def test_run_command_capture_replaces_non_utf8_stdout_and_stderr(self) -> None:
        """Captured run_command() must decode raw 0xff 0xfe bytes on both streams with U+FFFD."""
        stub = self._write_stub(
            "emit-both",
            "printf 'stdout-\\377\\376-ok\\n'\nprintf 'stderr-\\377\\376-warn\\n' >&2\nexit 2\n",
        )
        with contextlib.redirect_stdout(io.StringIO()):
            proc = self.installer.run_command([str(stub)], check=False, capture_output=True)
        self.assertEqual(proc.returncode, 2, "run_command(check=False) must return the child exit status")
        self.assertEqual(proc.stdout, "stdout-\ufffd\ufffd-ok\n", "stdout invalid UTF-8 bytes must become U+FFFD")
        self.assertEqual(proc.stderr, "stderr-\ufffd\ufffd-warn\n", "stderr invalid UTF-8 bytes must become U+FFFD")

    def test_run_command_uncaptured_omits_text_encoding_and_errors(self) -> None:
        """Uncaptured run_command() must not pass text=True, encoding, or errors to subprocess.run."""
        recorded = {}

        def fake_run(cmd, **kwargs):
            recorded.update(kwargs)
            return subprocess.CompletedProcess(cmd, 0)

        with mock.patch.object(self.installer.subprocess, "run", side_effect=fake_run), contextlib.redirect_stdout(io.StringIO()):
            proc = self.installer.run_command(["/bin/true"], capture_output=False)
        self.assertEqual(proc.returncode, 0)
        self.assertFalse(recorded["capture_output"], "capture_output=False must pass capture_output=False")
        self.assertFalse(recorded["text"], "capture_output=False must pass text=False")
        self.assertIsNone(recorded["encoding"], "capture_output=False must pass encoding=None")
        self.assertIsNone(recorded["errors"], "capture_output=False must pass errors=None")

    def test_process_command_and_clear_port_survive_non_utf8_ps_output(self) -> None:
        """process_command() and clear_openclaw_gateway_port() must handle non-UTF-8 ps command lines."""
        ps_stub = self._write_stub("ps", "printf 'openclaw gateway --label utf8-ok --raw \\377\\376\\n'\n")
        with mock.patch.object(self.installer, "find_command", side_effect=lambda name, **_: str(ps_stub) if name == "ps" else ""):
            self.assertEqual(self.installer.process_command(98765), "openclaw gateway --label utf8-ok --raw \ufffd\ufffd")

        foreign_ps = self._write_stub("ps-foreign", "printf '/usr/bin/custom-daemon --arg \\377\\376\\n'\n")
        port_out = io.StringIO()
        with mock.patch.object(self.installer, "gateway_port_listeners", return_value=["54321"]), \
             mock.patch.object(self.installer, "find_command", side_effect=lambda name, **_: str(foreign_ps) if name == "ps" else ""), \
             contextlib.redirect_stdout(port_out), \
             self.assertRaises(SystemExit) as ctx:
            self.installer.clear_openclaw_gateway_port(self._make_args())
        self.assertIn("pid 54321: /usr/bin/custom-daemon --arg \ufffd\ufffd", port_out.getvalue())
        self.assertIn("--gateway-port", str(ctx.exception), "SystemExit must advise --gateway-port")

    def test_gateway_port_listeners_parses_pids_with_non_utf8_fuser_and_lsof_noise(self) -> None:
        """Non-UTF-8 diagnostic bytes from fuser or lsof must not abort numeric PID parsing."""
        fuser_stub = self._write_stub("fuser", "printf '91234\\n'\nprintf '18789/tcp: \\377\\376\\n' >&2\n")
        lsof_stub = self._write_stub("lsof", "printf '95678\\n'\nprintf 'lsof-warn-\\377\\376\\n' >&2\n")
        args = self._make_args()
        for tool_name, stub_path, expected_pid in (("fuser", fuser_stub, "91234"), ("lsof", lsof_stub, "95678")):
            with self.subTest(tool=tool_name):
                with mock.patch.object(self.installer, "find_command", side_effect=lambda n, _t=tool_name, _p=stub_path, **_: str(_p) if n == _t else ""), \
                     contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(self.installer.gateway_port_listeners(args), [expected_pid])

    def test_print_gateway_logs_handles_non_utf8_journalctl_output(self) -> None:
        """journalctl lines containing invalid UTF-8 bytes on stdout or stderr must still print cleanly."""
        journal_stub = self._write_stub(
            "journalctl",
            "printf 'journal-entry-\\377\\376\\n'\nprintf 'journal-stderr-\\377\\376\\n' >&2\n",
        )
        args = self._make_args()
        out_buf, err_buf = io.StringIO(), io.StringIO()
        with mock.patch.object(self.installer, "find_command", side_effect=lambda name, **_: str(journal_stub) if name == "journalctl" else ""), \
             contextlib.redirect_stdout(out_buf), \
             contextlib.redirect_stderr(err_buf):
            self.installer.print_gateway_logs(args)
        self.assertIn("journal-entry-\ufffd\ufffd", out_buf.getvalue(), "sanitized journalctl stdout must be printed")
        self.assertIn("journal-stderr-\ufffd\ufffd", err_buf.getvalue(), "sanitized journalctl stderr must be printed")

    def test_wait_gateway_ready_and_smoke_survive_non_utf8_openclaw_output(self) -> None:
        """Both `openclaw gateway status --deep` and the agent smoke check must tolerate invalid UTF-8."""
        openclaw_stub = self._write_stub(
            "openclaw",
            "printf 'openclaw-out-\\377\\376\\n'\nprintf 'openclaw-err-\\377\\376\\n' >&2\nexit 1\n",
        )
        args = self._make_args()
        out_buf = io.StringIO()
        with mock.patch.object(self.installer, "find_command", side_effect=lambda name, **_: str(openclaw_stub) if name == "openclaw" else ""), \
             mock.patch.object(self.installer, "print_gateway_logs") as mock_logs, \
             contextlib.redirect_stdout(out_buf):
            ready = self.installer.wait_gateway_ready(args)
            smoke = self.installer.run_gateway_write_smoke(args, timeout=5)
        self.assertFalse(ready, "wait_gateway_ready() must return False when timeout is exhausted")
        mock_logs.assert_called_once_with(args)
        self.assertIn("openclaw-out-\ufffd\ufffd", out_buf.getvalue())
        self.assertIn("openclaw-err-\ufffd\ufffd", out_buf.getvalue())
        self.assertEqual(smoke.returncode, 1)
        self.assertEqual(smoke.stdout, "openclaw-out-\ufffd\ufffd\n")
        self.assertEqual(smoke.stderr, "openclaw-err-\ufffd\ufffd\n")

    def test_gateway_helpers_degrade_cleanly_on_real_enoexec_and_unreadable_log_dir(self) -> None:
        """Real ENOEXEC stubs for fuser/lsof/ps and a directory gateway log must not raise tracebacks."""
        bad_exec = self.bin_dir / "helper-bad"
        bad_exec.write_bytes(b"\x7fELF\x00\x00\x00\x00corrupt-exec\n")
        bad_exec.chmod(0o755)
        good_lsof = self._write_stub("lsof-ok", "printf '94444\\n'\n")
        args = self._make_args()
        with mock.patch.object(self.installer, "find_command", side_effect=lambda name, **_: {"fuser": str(bad_exec), "lsof": str(good_lsof)}.get(name, "")), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.installer.gateway_port_listeners(args), ["94444"])
        with mock.patch.object(self.installer, "find_command", side_effect=lambda name, **_: {"fuser": str(bad_exec), "lsof": str(bad_exec)}.get(name, "")), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.installer.gateway_port_listeners(args), [])
        with mock.patch.object(self.installer, "find_command", side_effect=lambda name, **_: str(bad_exec) if name == "ps" else ""):
            self.assertEqual(self.installer.process_command(94444), "")
        log_dir = Path(args.gateway_log)
        log_dir.mkdir()
        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf):
            self.assertEqual(self.installer.tail_file(log_dir), "")
        self.assertIn("Cannot read gateway log", err_buf.getvalue())


if __name__ == "__main__":
    unittest.main()
