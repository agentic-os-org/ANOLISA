# SPDX-License-Identifier: Apache-2.0
"""Check OpenClaw Gateway smoke diagnostics across terminal styles and streams."""

import importlib.util
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai/install-openclaw/scripts/install_openclaw.py"
)
SPEC = importlib.util.spec_from_file_location("install_openclaw_diagnostics", SCRIPT)
INSTALLER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(INSTALLER)


class GatewaySmokeDiagnosticsTest(unittest.TestCase):
    @unittest.skipUnless(os.name == "posix", "uses a shell stub")
    def test_styled_pairing_error_overrides_zero_exit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            stub = Path(directory) / "openclaw"
            stub.write_text(
                "#!/bin/sh\n"
                "printf 'hello\\n'\n"
                "printf '\\033[1mPairing\\033[0m required\\n' >&2\n",
                encoding="utf-8",
            )
            stub.chmod(0o700)
            args = SimpleNamespace(
                config=str(Path(directory) / "openclaw.json"), gateway_port=18789
            )
            env = {"PATH": directory, "HOME": directory}
            with mock.patch.dict(os.environ, env, clear=True):
                result = INSTALLER.run_gateway_write_smoke(args, timeout=5)

        self.assertEqual(result.returncode, 0)
        self.assertFalse(INSTALLER.gateway_smoke_succeeded(result))
        self.assertTrue(INSTALLER.gateway_scope_blocked(result))

    def test_wrapped_write_scope_error_requests_pairing_reset(self) -> None:
        result = subprocess.CompletedProcess(
            [], 1, stdout="Missing scope:\r\n  operator.write", stderr=""
        )
        self.assertTrue(INSTALLER.gateway_scope_blocked(result))

    def test_wrapped_disconnect_fails_without_requesting_pairing_reset(self) -> None:
        result = subprocess.CompletedProcess(
            [], 0, stdout="Gateway\ndisconnected", stderr=""
        )
        self.assertFalse(INSTALLER.gateway_smoke_succeeded(result))
        self.assertFalse(INSTALLER.gateway_scope_blocked(result))

    def test_unrelated_streams_cannot_form_a_pairing_error(self) -> None:
        result = subprocess.CompletedProcess(
            [], 0, stdout="pairing ", stderr="required fields"
        )
        self.assertTrue(INSTALLER.gateway_smoke_succeeded(result))
        self.assertFalse(INSTALLER.gateway_scope_blocked(result))


if __name__ == "__main__":
    unittest.main()
