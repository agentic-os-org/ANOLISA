# SPDX-License-Identifier: Apache-2.0
"""Verify install_openclaw.start_gateway handles subprocess.TimeoutExpired."""

import argparse
import contextlib
import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-openclaw/scripts/install_openclaw.py"


def _load_module():
    prev = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec = importlib.util.spec_from_file_location("install_openclaw_gw_timeout", SCRIPT)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.dont_write_bytecode = prev


def _make_args(**overrides):
    defaults = {
        "config": "",
        "doctor_fix": True,
        "dry_run": False,
        "gateway_command_timeout": 1,
        "gateway_port": 18789,
        "gateway_ready_timeout": 0,
    }
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


class OpenClawGatewayTimeoutTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load_module()

    def test_gateway_stop_timeout_continues_to_port_cleanup_and_restart(self) -> None:
        events: list[str] = []

        def fake_run_command(cmd, **kwargs):
            events.append(" ".join(cmd))
            if cmd[:3] == ["openclaw", "gateway", "stop"]:
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout", 1))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        stderr = io.StringIO()
        with (
            mock.patch.object(self.mod, "openclaw_env", return_value={}),
            mock.patch.object(self.mod, "run_command", side_effect=fake_run_command),
            mock.patch.object(self.mod, "clear_openclaw_gateway_port", side_effect=lambda _a: events.append("clear_port")),
            mock.patch.object(self.mod, "wait_gateway_ready", side_effect=lambda _a: events.append("wait_ready")),
            mock.patch.object(self.mod, "ensure_gateway_write_scope", side_effect=lambda _a: events.append("write_scope")),
            contextlib.redirect_stderr(stderr),
        ):
            self.mod.start_gateway(_make_args(doctor_fix=False))

        self.assertEqual(
            events,
            [
                "openclaw gateway stop",
                "clear_port",
                "openclaw gateway install --port 18789",
                "openclaw gateway restart",
                "wait_ready",
                "write_scope",
            ],
        )
        self.assertIn("openclaw gateway stop timed out after 1s", stderr.getvalue())

    def test_all_best_effort_gateway_steps_warn_and_continue_on_timeout(self) -> None:
        events: list[str] = []

        def fake_run_command(cmd, **kwargs):
            events.append(" ".join(cmd))
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout", 1))

        stderr = io.StringIO()
        with (
            mock.patch.object(self.mod, "openclaw_env", return_value={}),
            mock.patch.object(self.mod, "run_command", side_effect=fake_run_command),
            mock.patch.object(self.mod, "clear_openclaw_gateway_port", side_effect=lambda _a: events.append("clear_port")),
            mock.patch.object(self.mod, "wait_gateway_ready", side_effect=lambda _a: events.append("wait_ready")),
            mock.patch.object(self.mod, "ensure_gateway_write_scope", side_effect=lambda _a: events.append("write_scope")),
            contextlib.redirect_stderr(stderr),
        ):
            self.mod.start_gateway(_make_args(doctor_fix=True, gateway_command_timeout=2))

        self.assertEqual(
            events,
            [
                "openclaw doctor --fix",
                "openclaw gateway stop",
                "clear_port",
                "openclaw gateway install --port 18789",
                "openclaw gateway restart",
                "wait_ready",
                "write_scope",
            ],
        )
        warn_text = stderr.getvalue()
        for snippet in (
            "openclaw doctor --fix timed out after 2s",
            "openclaw gateway stop timed out after 2s",
            "openclaw gateway install --port 18789 timed out after 2s",
            "openclaw gateway restart timed out after 2s",
        ):
            self.assertIn(snippet, warn_text)

    def test_non_timeout_errors_still_propagate(self) -> None:
        with (
            mock.patch.object(self.mod, "openclaw_env", return_value={}),
            mock.patch.object(self.mod, "run_command", side_effect=OSError("missing binary")),
        ):
            with self.assertRaises(OSError):
                self.mod.start_gateway(_make_args(doctor_fix=False))

    def test_real_subprocess_timeout_on_gateway_stop_reaches_recovery(self) -> None:
        with tempfile.TemporaryDirectory(prefix="openclaw-gw-timeout-") as tmp:
            root = Path(tmp)
            trace = root / "trace.log"
            stub = root / "openclaw"
            stub.write_text(
                "#!/bin/sh\n"
                f'printf "%s\\n" "$*" >> "{trace}"\n'
                'if [ "$1" = "gateway" ] && [ "$2" = "stop" ]; then\n'
                "  sleep 2\n"
                "fi\n"
                "exit 0\n",
                encoding="utf-8",
            )
            stub.chmod(0o755)
            env = {
                "PATH": f"{root}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                "HOME": tmp,
            }
            events: list[str] = []
            stderr = io.StringIO()
            with (
                mock.patch.object(self.mod, "openclaw_env", return_value=env),
                mock.patch.object(self.mod, "clear_openclaw_gateway_port", side_effect=lambda _a: events.append("clear_port")),
                mock.patch.object(self.mod, "wait_gateway_ready", side_effect=lambda _a: events.append("wait_ready")),
                mock.patch.object(self.mod, "ensure_gateway_write_scope", side_effect=lambda _a: events.append("write_scope")),
                contextlib.redirect_stderr(stderr),
            ):
                self.mod.start_gateway(_make_args(doctor_fix=False, gateway_command_timeout=1))

            recorded = trace.read_text(encoding="utf-8").splitlines()
            self.assertEqual(
                recorded,
                [
                    "gateway stop",
                    "gateway install --port 18789",
                    "gateway restart",
                ],
            )
            self.assertEqual(events, ["clear_port", "wait_ready", "write_scope"])
            self.assertIn("openclaw gateway stop timed out after 1s", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
