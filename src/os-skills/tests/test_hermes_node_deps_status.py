# SPDX-License-Identifier: Apache-2.0
"""Do not report npm dependency success when npm install fails."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"


class HermesNodeDepsStatusTest(unittest.TestCase):
    def _run_install_node_deps(self, npm_result: str) -> str:
        source = SCRIPT.read_text(encoding="utf-8")
        start = source.index("install_node_deps() {")
        function = source[start : source.index("\n}", start) + 2]
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / "app"
            (project / "ui-tui").mkdir(parents=True)
            (project / "package.json").write_text("{}", encoding="utf-8")
            (project / "ui-tui" / "package.json").write_text("{}", encoding="utf-8")
            script = r"""
set -e
log_info() { echo "INFO: $*"; }
log_warn() { echo "WARN: $*"; }
log_success() { echo "SUCCESS: $*"; }
npm() { return "$NPM_RESULT"; }
npx() { return 0; }
"""
            script += function + "\ninstall_node_deps\n"
            env = {
                "HOME": directory,
                "PATH": os.environ["PATH"],
                "INSTALL_DIR": str(project),
                "INSTALL_MINIMAL": "false",
                "DISTRO": "test",
                "HAS_NODE": "true",
                "NPM_REGISTRY": "https://mirror.example.invalid/",
                "NPM_RESULT": npm_result,
            }
            result = subprocess.run(
                ["bash", "-c", script],
                cwd=directory,
                env=env,
                text=True,
                capture_output=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout

    def test_failed_npm_install_does_not_report_success(self) -> None:
        output = self._run_install_node_deps("1")
        self.assertIn("WARN: npm install failed", output)
        self.assertNotIn("SUCCESS: Node.js dependencies installed", output)
        self.assertIn("WARN: TUI npm install failed", output)
        self.assertNotIn("SUCCESS: TUI dependencies installed", output)

    def test_successful_npm_install_reports_success(self) -> None:
        output = self._run_install_node_deps("0")
        self.assertIn("SUCCESS: Node.js dependencies installed", output)
        self.assertIn("SUCCESS: TUI dependencies installed", output)
        self.assertNotIn("WARN: npm install failed", output)
        self.assertNotIn("WARN: TUI npm install failed", output)


if __name__ == "__main__":
    unittest.main()
