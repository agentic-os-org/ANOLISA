# SPDX-License-Identifier: Apache-2.0
"""Keep the Hermes package mirror local to the Node dependency step."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"


class HermesNpmRegistryTest(unittest.TestCase):
    def run_step(self, **settings: str) -> list[str]:
        source = SCRIPT.read_text(encoding="utf-8")
        start = source.index("install_node_deps() {")
        function = source[start : source.index("\n}", start) + 2]
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            project = home / "local package"
            project.mkdir()
            (project / "package.json").write_text("{}", encoding="utf-8")
            script = r"""
set -e
log_info() { :; }
log_warn() { :; }
log_success() { :; }
npm() {
    echo "npm $*"
    return "$NPM_RESULT"
}
npx() {
    # Read the exported registry from a child process.
    bash -c 'echo "npx registry=$npm_config_registry"'
}
"""
            script += (
                function + '\ninstall_node_deps\necho "after=$npm_config_registry"'
            )
            env = {
                "HOME": directory,
                "PATH": os.environ["PATH"],
                "INSTALL_DIR": str(project),
                "INSTALL_MINIMAL": "false",
                "DISTRO": "test",
                "HAS_NODE": "true",
                "NPM_RESULT": "0",
                "NPM_REGISTRY": "https://mirror.example.invalid/",
                "npm_config_registry": "https://caller.example.invalid/",
                **settings,
            }
            result = subprocess.run(
                ["bash", "-c", script],
                cwd=home,
                env=env,
                text=True,
                capture_output=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.splitlines()

    def test_full_install_does_not_set_user_config(self) -> None:
        for status in ("0", "1"):
            with self.subTest(status=status):
                self.assertEqual(
                    self.run_step(NPM_RESULT=status),
                    [
                        "npm install --registry=https://mirror.example.invalid/ --silent",
                        "npx registry=https://mirror.example.invalid/",
                        "after=https://caller.example.invalid/",
                    ],
                )

    def test_skipped_install_keeps_the_caller_registry(self) -> None:
        for settings in (
            {"HAS_NODE": "false"},
            {"INSTALL_MINIMAL": "true"},
            {"DISTRO": "termux"},
        ):
            with self.subTest(**settings):
                self.assertEqual(
                    self.run_step(**settings), ["after=https://caller.example.invalid/"]
                )
