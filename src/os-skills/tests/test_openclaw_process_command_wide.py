# SPDX-License-Identifier: Apache-2.0
"""Regression tests for wide `ps -ww` inspection in install_openclaw.py.

Verifies that `process_command()` requests untruncated command lines with
`ps -ww -p <pid> -o command=` so long Node/OpenClaw gateway paths are not
clipped under narrow `COLUMNS` or piped macOS/BSD `ps`, falls back once to
`ps -p <pid> -o command=` for strict POSIX/BusyBox `ps`, and returns `""`
on vanished PIDs or non-zero exits without leaking stdout.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import shutil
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
    spec = importlib.util.spec_from_file_location("install_openclaw_ps_wide", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class OpenClawProcessCommandWideTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.installer = _load_installer()

    @unittest.skipUnless(
        os.name == "posix" and shutil.which("ps") and shutil.which("sh"),
        "POSIX ps and sh are required",
    )
    def test_live_long_openclaw_command_survives_narrow_columns(self) -> None:
        """Real `ps` under COLUMNS=80/40 must yield the full OpenClaw argv."""
        with tempfile.TemporaryDirectory(prefix="ps-wide-test-") as td:
            root = Path(td)
            node_argv0 = str(root / "home/developer/.nvm/versions/node/v22.14.0/bin/node")
            script = (
                root / "home/developer/.nvm/versions/node/v22.14.0/lib"
                / "node_modules/openclaw/dist/gateway.mjs"
            )
            script.parent.mkdir(parents=True)
            script.write_text("printf 'ready\\n'\nread _ || true\n", encoding="utf-8")
            expected_cmd = f"{node_argv0} {script} --port 18789"
            self.assertGreater(len(expected_cmd), 120)

            proc = subprocess.Popen(
                [node_argv0, str(script), "--port", "18789"],
                executable=shutil.which("sh"),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                universal_newlines=True,
            )
            try:
                assert proc.stdout is not None
                self.assertEqual(proc.stdout.readline().strip(), "ready")
                for columns in ("80", "40"):
                    with self.subTest(columns=columns), mock.patch.dict(
                        os.environ, {"COLUMNS": columns}
                    ):
                        command = self.installer.process_command(proc.pid)
                        self.assertEqual(command, expected_cmd)
                        self.assertTrue(self.installer.is_openclaw_listener_command(command))

                args = SimpleNamespace(dry_run=False, gateway_port=18789, gateway_status_timeout=5)
                stopped = set()

                def fake_kill(pid: int, sig: int) -> None:
                    if sig == 15:
                        stopped.add(pid)
                    elif sig == 0 and pid in stopped:
                        raise ProcessLookupError(3, "No such process")

                with mock.patch.dict(os.environ, {"COLUMNS": "80"}), \
                     mock.patch.object(self.installer, "gateway_port_listeners", side_effect=[[str(proc.pid)], []]), \
                     mock.patch.object(self.installer.os, "kill", side_effect=fake_kill) as kill_mock, \
                     contextlib.redirect_stdout(io.StringIO()):
                    self.installer.clear_openclaw_gateway_port(args)
                self.assertEqual(
                    kill_mock.call_args_list,
                    [mock.call(proc.pid, 15), mock.call(proc.pid, 0)],
                )
            finally:
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    if stream is not None:
                        stream.close()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)

    def test_strict_posix_ps_rejecting_ww_falls_back_once(self) -> None:
        """Non-zero `ps -ww` with stderr falls back once to `ps -p <pid> -o command=`."""
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            if "-ww" in cmd:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="ps: illegal option -- w\n")
            return subprocess.CompletedProcess(
                cmd, 0, stdout="  /usr/local/bin/openclaw gateway --port 18789  \n", stderr=""
            )

        with mock.patch.object(self.installer, "resolve_command", side_effect=lambda argv: ["/bin/ps", *argv[1:]]), \
             mock.patch.object(self.installer.subprocess, "run", side_effect=fake_run):
            result = self.installer.process_command(4242)

        self.assertEqual(result, "/usr/local/bin/openclaw gateway --port 18789")
        self.assertEqual(
            calls,
            [
                ["/bin/ps", "-ww", "-p", "4242", "-o", "command="],
                ["/bin/ps", "-p", "4242", "-o", "command="],
            ],
        )

    def test_vanished_pid_skips_fallback_and_nonzero_stdout_is_ignored(self) -> None:
        """Vanished PIDs skip fallback; non-zero stdout is never returned."""
        resolve_ps = mock.patch.object(
            self.installer, "resolve_command", side_effect=lambda argv: ["/bin/ps", *argv[1:]]
        )
        for label, stderr_text, stdout_text in (
            ("vanished_empty_stderr", "", ""),
            ("vanished_whitespace_stderr", " \n", ""),
            ("nonzero_stdout_empty_stderr", "", "usage: ps -p pid\n"),
        ):
            with self.subTest(case=label), resolve_ps, mock.patch.object(
                self.installer.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(["/bin/ps"], 1, stdout=stdout_text, stderr=stderr_text),
            ) as run_mock:
                self.assertEqual(self.installer.process_command(4242), "")
                run_mock.assert_called_once()
                self.assertEqual(run_mock.call_args.args[0], ["/bin/ps", "-ww", "-p", "4242", "-o", "command="])

        both_fail = [
            subprocess.CompletedProcess(["/bin/ps"], 1, stdout="bad -ww\n", stderr="unknown -w\n"),
            subprocess.CompletedProcess(["/bin/ps"], 2, stdout="bad pid\n", stderr="invalid pid\n"),
        ]
        with resolve_ps, mock.patch.object(self.installer.subprocess, "run", side_effect=both_fail) as run_mock:
            self.assertEqual(self.installer.process_command(4242), "")
        self.assertEqual(run_mock.call_count, 2)


if __name__ == "__main__":
    unittest.main()
