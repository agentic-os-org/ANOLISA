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

    def test_check_node_probe_controls_install_node_deps_execution(self) -> None:
        source = SCRIPT.read_text(encoding="utf-8")
        check_start, deps_start = source.index("check_node() {"), source.index("install_node_deps() {")
        check_fn = source[check_start : source.index("\n}", check_start) + 2]
        deps_fn = source[deps_start : source.index("\n}", deps_start) + 2]
        for managed_works in (False, True):
            with self.subTest(managed_works=managed_works), tempfile.TemporaryDirectory() as directory:
                root, bindir, project, managed_bin = Path(directory), Path(directory) / "bin", Path(directory) / "app", Path(directory) / ".hermes/node/bin"
                for folder in (bindir, managed_bin, project / "ui-tui"):
                    folder.mkdir(parents=True, exist_ok=True)
                for pkg_json in (project / "package.json", project / "ui-tui" / "package.json"):
                    pkg_json.write_text("{}", encoding="utf-8")
                for target, body in (
                    (bindir / "node", "#!/bin/sh\necho broken shim >&2\nexit 127\n"), (bindir / "npm", "#!/bin/sh\necho BROKEN_PATH_NPM\nexit 99\n"),
                    (managed_bin / "node", '#!/bin/sh\necho "v22.14.0"\n' if managed_works else "#!/bin/sh\nexit 1\n"), (managed_bin / "npm", "#!/bin/sh\necho MANAGED_NPM_OK\nexit 0\n"),
                ):
                    target.write_text(body, encoding="utf-8")
                    target.chmod(0o755)
                script = (
                    'set -e\nlog_info() { echo "INFO: $*"; }; log_warn() { echo "WARN: $*"; }; log_success() { echo "SUCCESS: $*"; }\n'
                    f"install_node() {{ HAS_NODE=false; }}\n{check_fn}\n{deps_fn}\ncheck_node\ninstall_node_deps\n"
                )
                env = {"HOME": str(root), "HERMES_HOME": str(root / ".hermes"), "PATH": str(bindir), "INSTALL_DIR": str(project), "INSTALL_MINIMAL": "false", "DISTRO": "ubuntu", "NODE_VERSION": "22", "HAS_NODE": "true", "NPM_REGISTRY": "https://mirror.example.invalid/"}
                result = subprocess.run(["/bin/bash", "-c", script], cwd=root, env=env, text=True, capture_output=True, timeout=10, check=False)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertNotIn("BROKEN_PATH_NPM", result.stdout)
                if managed_works:
                    self.assertIn("SUCCESS: Node.js v22.14.0 found (Hermes-managed)", result.stdout)
                    self.assertIn("MANAGED_NPM_OK", result.stdout)
                    self.assertIn("SUCCESS: Node.js dependencies installed", result.stdout)
                    self.assertNotIn("SUCCESS: Browser engine setup complete", result.stdout)
                else:
                    self.assertNotIn("MANAGED_NPM_OK", result.stdout)
                    self.assertNotIn("SUCCESS: Node.js dependencies installed", result.stdout)

    def test_playwright_status_is_tracked_independently_of_npm_install_outcome(self) -> None:
        source = SCRIPT.read_text(encoding="utf-8")
        start = source.index("install_node_deps() {")
        function = source[start : source.index("\n}", start) + 2]
        for distro, npm_exit, npx_exit in (("ubuntu", "0", "1"), ("macos", "0", "1"), ("macos", "1", "0")):
            with self.subTest(distro=distro, npm_exit=npm_exit, npx_exit=npx_exit), tempfile.TemporaryDirectory() as directory:
                root, bindir, project = Path(directory), Path(directory) / "bin", Path(directory) / "app"
                for folder in (bindir, project / "ui-tui"):
                    folder.mkdir(parents=True, exist_ok=True)
                for pkg_json in (project / "package.json", project / "ui-tui" / "package.json"):
                    pkg_json.write_text("{}", encoding="utf-8")
                for cmd_name, code in (("npm", npm_exit), ("npx", npx_exit)):
                    stub = bindir / cmd_name
                    stub.write_text(f"#!/bin/sh\nexit {code}\n", encoding="utf-8")
                    stub.chmod(0o755)
                harness = (
                    'set -e\nlog_info() { echo "INFO: $*"; }; log_warn() { echo "WARN: $*"; }; log_success() { echo "SUCCESS: $*"; }\n'
                    f"{function}\ninstall_node_deps\n"
                )
                env = {"HOME": str(root), "PATH": str(bindir), "INSTALL_DIR": str(project), "INSTALL_MINIMAL": "false", "DISTRO": distro, "HAS_NODE": "true", "NPM_REGISTRY": "https://mirror.example.invalid/"}
                result = subprocess.run(["/bin/bash", "-c", harness], cwd=root, env=env, text=True, capture_output=True, timeout=10, check=False)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual("SUCCESS: Browser engine setup complete" in result.stdout, npx_exit == "0")
                self.assertEqual("WARN: Playwright browser installation failed" in result.stdout, npx_exit != "0")
                self.assertEqual("SUCCESS: Node.js dependencies installed" in result.stdout, npm_exit == "0")


if __name__ == "__main__":
    unittest.main()
