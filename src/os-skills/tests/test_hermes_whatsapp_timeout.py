# SPDX-License-Identifier: Apache-2.0
"""WhatsApp Bridge installs use a portable 120-second timeout when available."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "POSIX bash required")
class HermesWhatsAppTimeoutTest(unittest.TestCase):
    def _run_bridge_install(self, *, timeout: bool, gtimeout: bool, wrapper_exit: int = 0):
        source = SCRIPT.read_text(encoding="utf-8")
        start = source.index("install_node_deps() {")
        function = source[start : source.index("\n}", start) + 2]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bindir = root / "bin"
            project = root / "app"
            bridge = project / "scripts" / "whatsapp-bridge"
            bindir.mkdir()
            bridge.mkdir(parents=True)
            (project / "package.json").write_text("{}", encoding="utf-8")
            (bridge / "package.json").write_text("{}", encoding="utf-8")
            calls = root / "calls.log"

            def write_stub(name: str, prefix: str, exit_code: int = 0) -> None:
                stub = bindir / name
                stub.write_text(
                    "#!/bin/sh\n"
                    f"printf '{prefix}|%s|%s\\n' \"$PWD\" \"$*\" >> \"$CALL_LOG\"\n"
                    f"exit {exit_code}\n",
                    encoding="utf-8",
                )
                stub.chmod(0o755)

            write_stub("npm", "npm")
            write_stub("npx", "npx")
            if timeout:
                write_stub("timeout", "timeout", wrapper_exit)
            if gtimeout:
                write_stub("gtimeout", "gtimeout", wrapper_exit)

            harness = (
                "set -e\n"
                'log_info() { echo "INFO: $*"; }\n'
                'log_warn() { echo "WARN: $*"; }\n'
                'log_success() { echo "SUCCESS: $*"; }\n'
                + function
                + "\ninstall_node_deps\n"
            )
            env = {
                "HOME": directory,
                "PATH": str(bindir),
                "INSTALL_DIR": str(project),
                "INSTALL_MINIMAL": "false",
                "DISTRO": "macos",
                "HAS_NODE": "true",
                "NPM_REGISTRY": "https://mirror.example.invalid/",
                "CALL_LOG": str(calls),
            }
            result = subprocess.run(
                ["/bin/bash", "-c", harness],
                cwd=directory,
                env=env,
                text=True,
                capture_output=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            log = calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []
            bridge_lines = [
                line
                for line in log
                if line.split("|")[1] == str(bridge.resolve())
                or line.split("|")[1] == str(bridge)
            ]
            return result, bridge_lines

    def test_uses_gnu_timeout_with_120_seconds_when_available(self) -> None:
        result, bridge_lines = self._run_bridge_install(timeout=True, gtimeout=False)
        self.assertIn("Installing WhatsApp Bridge dependencies (timeout 120s)", result.stdout)
        self.assertIn("SUCCESS: WhatsApp Bridge dependencies installed", result.stdout)
        self.assertTrue(
            any(
                line.startswith("timeout|")
                and line.endswith("|120 npm install --registry=https://mirror.example.invalid/ --silent")
                for line in bridge_lines
            ),
            bridge_lines,
        )

    def test_prefers_timeout_when_both_gtimeout_and_timeout_exist(self) -> None:
        _, bridge_lines = self._run_bridge_install(timeout=True, gtimeout=True)
        prefixes = [line.split("|")[0] for line in bridge_lines]
        self.assertIn("timeout", prefixes)
        self.assertNotIn("gtimeout", prefixes)

    def test_uses_gtimeout_with_120_seconds_when_gnu_timeout_is_missing(self) -> None:
        result, bridge_lines = self._run_bridge_install(timeout=False, gtimeout=True)
        self.assertIn("Installing WhatsApp Bridge dependencies (timeout 120s)", result.stdout)
        self.assertTrue(
            any(
                line.startswith("gtimeout|")
                and line.endswith("|120 npm install --registry=https://mirror.example.invalid/ --silent")
                for line in bridge_lines
            ),
            bridge_lines,
        )

    def test_runs_npm_directly_when_no_timeout_command_is_available(self) -> None:
        result, bridge_lines = self._run_bridge_install(timeout=False, gtimeout=False)
        self.assertIn(
            "Installing WhatsApp Bridge dependencies (no timeout command available)",
            result.stdout,
        )
        self.assertNotIn("(timeout 120s)", result.stdout)
        self.assertIn("SUCCESS: WhatsApp Bridge dependencies installed", result.stdout)
        self.assertTrue(
            any(
                line.startswith("npm|")
                and line.endswith("|install --registry=https://mirror.example.invalid/ --silent")
                for line in bridge_lines
            ),
            bridge_lines,
        )

    def test_wrapper_failure_warns_without_claiming_success(self) -> None:
        result, _ = self._run_bridge_install(timeout=True, gtimeout=False, wrapper_exit=1)
        self.assertNotIn("SUCCESS: WhatsApp Bridge dependencies installed", result.stdout)
        self.assertIn("WARN: WhatsApp Bridge npm install timed out or failed", result.stdout)


if __name__ == "__main__":
    unittest.main()
