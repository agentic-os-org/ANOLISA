#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""A gateway that never started must not be reported as started.

maybe_start_gateway() launched `nohup "$HERMES_CMD" gateway` and printed
"Gateway started (PID ...)" without checking the process survived, so a
missing or unusable hermes entry point produced a success line while the
log only held "nohup: hermes: No such file or directory".
"""
from __future__ import annotations

import errno
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

INSTALLER = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"
SURROGATE_TOKEN = "sk" + "-gateway-liveness-token"


def _is_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError as exc:
        return exc.errno != errno.ESRCH


class HermesGatewayStartLivenessTests(unittest.TestCase):
    def _run(self, hermes_body: str | None) -> tuple[subprocess.CompletedProcess, list[int]]:
        source = INSTALLER.read_text(encoding="utf-8")
        function = re.search(r"^maybe_start_gateway\(\) \{.*?^\}\n", source, re.M | re.S)
        self.assertIsNotNone(function, "maybe_start_gateway() missing from install.sh")
        with tempfile.TemporaryDirectory(prefix="hermes-gateway-") as tmp:
            root = Path(tmp)
            home = root / "hermes"
            (home / "logs").mkdir(parents=True)
            (home / ".env").write_text(f"TELEGRAM_BOT_TOKEN={SURROGATE_TOKEN}\n", encoding="utf-8")
            bin_dir = root / "bin"
            bin_dir.mkdir()
            for tool in ("nohup", "sleep", "ps", "tr"):
                resolved = shutil.which(tool)
                if resolved:
                    os.symlink(resolved, bin_dir / tool)
            hermes = bin_dir / "hermes"
            if hermes_body is not None:
                hermes.write_text("#!/bin/bash\n" + hermes_body, encoding="utf-8")
                hermes.chmod(0o755)
            pid_file = root / "gateway.pid"
            (root / "userhome").mkdir()
            script = '''set -e
log_info() { printf 'INFO: %s\\n' "$*"; }
log_warn() { printf 'WARN: %s\\n' "$*"; }
log_success() { printf 'SUCCESS: %s\\n' "$*"; }
log_error() { printf 'ERROR: %s\\n' "$*"; }
prompt_yes_no() { return 0; }
can_use_tty() { return 0; }
_read_env_value() { printf 'real-token-1\\n'; }
_is_env_enabled() { return 1; }
get_hermes_command_path() { printf '%s\\n' "$HERMES_TEST_CMD"; }
''' + function.group() + "\nmaybe_start_gateway\nprintf 'finished\\n'\n"
            result = subprocess.run(
                ["/bin/bash", "-c", script],
                cwd=root,
                env={
                    "HOME": str(root / "userhome"),
                    # Only our stubs: real coreutils plus a hermes shim, no systemctl.
                    "PATH": str(bin_dir),
                    "HERMES_HOME": str(home),
                    "HERMES_TEST_CMD": str(hermes),
                    "IS_INTERACTIVE": "true",
                    "DISTRO": "ubuntu",
                    "GATEWAY_PID_FILE": str(pid_file),
                },
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            pids = []
            if pid_file.is_file():
                raw = pid_file.read_text(encoding="utf-8").strip()
                if raw.isdigit():
                    pids.append(int(raw))
        return result, pids

    def _cleanup(self, pids: list[int]) -> None:
        for pid in pids:
            for sig in (15, 9):
                if _is_alive(pid):
                    try:
                        os.kill(pid, sig)
                    except OSError:
                        break

    def test_dead_entry_point_is_not_reported_as_started(self) -> None:
        for label, body in (("missing", None), ("unusable", "exit 127\n")):
            with self.subTest(entry_point=label):
                result, pids = self._run(hermes_body=body)
                self.addCleanup(self._cleanup, pids)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("WARN: Gateway did not start", result.stdout)
                self.assertNotIn("SUCCESS: Gateway started", result.stdout)
                self.assertIn("finished", result.stdout, "the installer must keep going")

    def test_live_gateway_is_reported_started(self) -> None:
        result, pids = self._run(hermes_body='echo "$$" > "$GATEWAY_PID_FILE"\n/bin/sleep 30\n')
        self.addCleanup(self._cleanup, pids)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("SUCCESS: Gateway started", result.stdout)
        self.assertTrue(pids and _is_alive(pids[0]), "the started gateway should still be running")


if __name__ == "__main__":
    unittest.main()
