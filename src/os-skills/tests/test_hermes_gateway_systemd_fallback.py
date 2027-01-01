# Copyright 2026 Alibaba Cloud
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Regression tests for systemd user-bus fallback in maybe_start_gateway()."""

from __future__ import annotations

import errno
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from typing import List, Optional, Tuple

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "install-hermes"
    / "scripts"
    / "install.sh"
)
BASH = shutil.which("bash")
SURROGATE_TOKEN = "sk" + "-gateway-systemd-fallback-token"


def _script_without_main() -> str:
    source = SCRIPT.read_text(encoding="utf-8").rstrip()
    if not source.endswith("\nmain"):
        raise AssertionError("install.sh must end with a bare main call")
    return source[: -len("main")]


def _write_exec(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


def _is_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError as exc:
        return exc.errno != errno.ESRCH


@unittest.skipUnless(os.name == "posix" and BASH, "requires POSIX bash")
class HermesGatewaySystemdFallbackTests(unittest.TestCase):
    def _cleanup_pids(self, pids: List[int]) -> None:
        for pid in pids:
            for sig in (15, 9):
                if not _is_alive(pid):
                    break
                try:
                    os.kill(pid, sig)
                except OSError:
                    break
                deadline = time.monotonic() + 1.0
                while time.monotonic() < deadline and _is_alive(pid):
                    time.sleep(0.05)

    def _run_gateway(
        self,
        *,
        systemctl_script: Optional[str],
        hermes_script: str,
        distro: str = "ubuntu",
    ) -> Tuple[
        subprocess.CompletedProcess,
        List[str],
        List[str],
        List[int],
        str,
        Path,
    ]:
        tmp_dir = tempfile.TemporaryDirectory(prefix="hermes-gw-systemd-")
        self.addCleanup(tmp_dir.cleanup)

        root = Path(tmp_dir.name).resolve()
        user_home = root / "user home"
        hermes_home = root / "custom hermes home"
        (hermes_home / "logs").mkdir(parents=True)
        (hermes_home / ".env").write_text(
            f"TELEGRAM_BOT_TOKEN={SURROGATE_TOKEN}\n",
            encoding="utf-8",
        )

        hermes_calls_file = root / "hermes_calls.log"
        systemctl_calls_file = root / "systemctl_calls.log"
        pid_file = root / "gateway.pid"

        _write_exec(user_home / ".local" / "bin" / "hermes", hermes_script)

        bin_dir = root / "bin"
        bin_dir.mkdir()
        for tool in ("nohup", "sleep", "ps"):
            located = shutil.which(tool)
            if located:
                os.symlink(located, bin_dir / tool)
        if systemctl_script is not None:
            _write_exec(bin_dir / "systemctl", systemctl_script)

        harness = (
            _script_without_main()
            + "\nlog_info() { printf 'INFO: %s\\n' \"$*\"; }\n"
            + "log_warn() { printf 'WARN: %s\\n' \"$*\"; }\n"
            + "log_success() { printf 'SUCCESS: %s\\n' \"$*\"; }\n"
            + "log_error() { printf 'ERROR: %s\\n' \"$*\"; }\n"
            + "can_use_tty() { return 0; }\n"
            + "prompt_yes_no() { return 0; }\n"
            + f'DISTRO="{distro}"\n'
            + "IS_INTERACTIVE=true\n"
            + "maybe_start_gateway\n"
            + "printf 'finished\\n'\n"
        )

        result = subprocess.run(
            [BASH, "-s", "--", "--hermes-home", str(hermes_home)],
            cwd=root,
            input=harness,
            env={
                "HOME": str(user_home),
                "PATH": str(bin_dir),
                "HERMES_CALLS_LOG": str(hermes_calls_file),
                "SYSTEMCTL_CALLS_LOG": str(systemctl_calls_file),
                "GATEWAY_PID_FILE": str(pid_file),
            },
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

        pids: List[int] = []
        if pid_file.is_file():
            raw = pid_file.read_text(encoding="utf-8").strip()
            if raw.isdigit():
                pids.append(int(raw))
        self.addCleanup(self._cleanup_pids, pids)

        hermes_calls = (
            hermes_calls_file.read_text(encoding="utf-8").splitlines()
            if hermes_calls_file.is_file()
            else []
        )
        systemctl_calls = (
            systemctl_calls_file.read_text(encoding="utf-8").splitlines()
            if systemctl_calls_file.is_file()
            else []
        )
        gateway_log_path = hermes_home / "logs" / "gateway.log"
        gateway_log = (
            gateway_log_path.read_text(encoding="utf-8")
            if gateway_log_path.is_file()
            else ""
        )
        return result, hermes_calls, systemctl_calls, pids, gateway_log, hermes_home

    def _live_hermes_stub(self) -> str:
        return (
            "#!/bin/sh\n"
            'printf "%s|%s\\n" "$*" "${HERMES_HOME:-UNSET}" >> "$HERMES_CALLS_LOG"\n'
            'if [ "$1" = "gateway" ] && [ "$#" -eq 1 ]; then\n'
            '    printf "%s\\n" "$$" > "$GATEWAY_PID_FILE"\n'
            '    printf "gateway-home=%s\\n" "${HERMES_HOME:-UNSET}"\n'
            "    exec sleep 30\n"
            "fi\n"
            'if [ "$1" = "gateway" ] && [ "$2" = "install" ]; then\n'
            "    exit 1\n"
            "fi\n"
            "exit 0\n"
        )

    def test_systemctl_without_user_bus_falls_back_to_background_gateway(self) -> None:
        cases = (
            (
                "docker_no_pid1_systemd",
                "System has not been booted with systemd as init system (PID 1). Can't operate.",
            ),
            (
                "wsl2_or_session_no_user_bus",
                "Failed to connect to user scope bus via local transport: No such file or directory",
            ),
        )
        for label, stderr_msg in cases:
            with self.subTest(env=label):
                systemctl_stub = (
                    "#!/bin/sh\n"
                    'printf "%s\\n" "$*" >> "$SYSTEMCTL_CALLS_LOG"\n'
                    f'printf "%s\\n" "{stderr_msg}" >&2\n'
                    "exit 1\n"
                )
                (
                    result,
                    hermes_calls,
                    systemctl_calls,
                    pids,
                    gateway_log,
                    hermes_home,
                ) = self._run_gateway(
                    systemctl_script=systemctl_stub,
                    hermes_script=self._live_hermes_stub(),
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(hermes_calls, [f"gateway|{hermes_home}"])
                self.assertEqual(systemctl_calls, ["--user show-environment"])
                self.assertIn(
                    "INFO: systemd user session not available — starting gateway in background...",
                    result.stdout,
                )
                self.assertIn("SUCCESS: Gateway started (PID ", result.stdout)
                self.assertNotIn("Installing systemd service...", result.stdout)
                self.assertNotIn("Systemd install failed", result.stdout)
                self.assertNotIn(stderr_msg, result.stdout + result.stderr)
                self.assertIn("finished", result.stdout)
                self.assertTrue(pids and _is_alive(pids[0]), "fallback gateway should stay alive")
                self.assertIn(f"gateway-home={hermes_home}", gateway_log)

    def test_systemctl_without_user_bus_still_verifies_background_liveness(self) -> None:
        systemctl_stub = (
            "#!/bin/sh\n"
            'printf "%s\\n" "$*" >> "$SYSTEMCTL_CALLS_LOG"\n'
            'printf "Failed to connect to bus: No such file or directory\\n" >&2\n'
            "exit 1\n"
        )
        dead_hermes = (
            "#!/bin/sh\n"
            'printf "%s|%s\\n" "$*" "${HERMES_HOME:-UNSET}" >> "$HERMES_CALLS_LOG"\n'
            "exit 127\n"
        )
        (
            result,
            hermes_calls,
            systemctl_calls,
            _,
            _,
            hermes_home,
        ) = self._run_gateway(
            systemctl_script=systemctl_stub,
            hermes_script=dead_hermes,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(hermes_calls, [f"gateway|{hermes_home}"])
        self.assertEqual(systemctl_calls, ["--user show-environment"])
        self.assertIn("WARN: Gateway did not start", result.stdout)
        self.assertNotIn("SUCCESS: Gateway started", result.stdout)
        self.assertIn("finished", result.stdout)

    def test_healthy_systemctl_user_bus_uses_systemd_service(self) -> None:
        systemctl_stub = (
            "#!/bin/sh\n"
            'printf "%s\\n" "$*" >> "$SYSTEMCTL_CALLS_LOG"\n'
            'if [ "$1" = "--user" ] && [ "$2" = "show-environment" ]; then\n'
            '    printf "PATH=/usr/bin\\n"\n'
            "    exit 0\n"
            "fi\n"
            "exit 2\n"
        )
        hermes_stub = (
            "#!/bin/sh\n"
            'printf "%s|%s\\n" "$*" "${HERMES_HOME:-UNSET}" >> "$HERMES_CALLS_LOG"\n'
            "exit 0\n"
        )
        (
            result,
            hermes_calls,
            systemctl_calls,
            pids,
            _,
            hermes_home,
        ) = self._run_gateway(
            systemctl_script=systemctl_stub,
            hermes_script=hermes_stub,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(systemctl_calls, ["--user show-environment"])
        self.assertEqual(
            hermes_calls,
            [f"gateway install|{hermes_home}", f"gateway start|{hermes_home}"],
        )
        self.assertIn("INFO: Installing systemd service...", result.stdout)
        self.assertIn("SUCCESS: Gateway service installed", result.stdout)
        self.assertIn("SUCCESS: Gateway started! Your bot is now online.", result.stdout)
        self.assertNotIn("PATH=/usr/bin", result.stdout)
        self.assertEqual(pids, [])

    def test_missing_systemctl_falls_back_to_background_gateway(self) -> None:
        (
            result,
            hermes_calls,
            systemctl_calls,
            pids,
            gateway_log,
            hermes_home,
        ) = self._run_gateway(
            systemctl_script=None,
            hermes_script=self._live_hermes_stub(),
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(systemctl_calls, [])
        self.assertEqual(hermes_calls, [f"gateway|{hermes_home}"])
        self.assertIn(
            "INFO: systemd not available — starting gateway in background...",
            result.stdout,
        )
        self.assertIn("SUCCESS: Gateway started (PID ", result.stdout)
        self.assertTrue(pids and _is_alive(pids[0]), "background gateway should stay alive")
        self.assertIn(f"gateway-home={hermes_home}", gateway_log)

    def test_termux_skips_systemctl_probe_even_when_systemctl_exists(self) -> None:
        systemctl_stub = (
            "#!/bin/sh\n"
            'printf "%s\\n" "$*" >> "$SYSTEMCTL_CALLS_LOG"\n'
            "exit 0\n"
        )
        (
            result,
            hermes_calls,
            systemctl_calls,
            pids,
            _,
            hermes_home,
        ) = self._run_gateway(
            systemctl_script=systemctl_stub,
            hermes_script=self._live_hermes_stub(),
            distro="termux",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(systemctl_calls, [])
        self.assertEqual(hermes_calls, [f"gateway|{hermes_home}"])
        self.assertIn(
            "INFO: Termux detected — starting gateway in best-effort background mode...",
            result.stdout,
        )
        self.assertIn("SUCCESS: Gateway started (PID ", result.stdout)
        self.assertTrue(pids and _is_alive(pids[0]), "termux gateway should stay alive")


if __name__ == "__main__":
    unittest.main()
