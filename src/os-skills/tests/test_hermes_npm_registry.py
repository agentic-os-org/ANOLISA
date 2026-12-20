# SPDX-License-Identifier: Apache-2.0
"""Keep the Hermes package mirror local to the Node dependency step."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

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

    def test_unusable_extracted_node_causes_install_node_deps_to_skip_cleanly(self) -> None:
        source = SCRIPT.read_text(encoding="utf-8")
        funcs = "\n".join(source[s : source.index("\n}", s) + 2] for s in (source.index("install_node() {"), source.index("install_node_deps() {")))
        for label, payload in (("exit_127", "#!/bin/sh\nexit 127\n"), ("whitespace_only", "#!/bin/sh\nprintf '  \\r\\n'\n")):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as directory:
                home, project, tmp_dir = Path(directory), Path(directory) / "project", Path(directory) / "tmp"
                project.mkdir(); tmp_dir.mkdir()
                (project / "package.json").write_text("{}", encoding="utf-8")
                payload_file = home / "bad_node.sh"
                payload_file.write_text(payload, encoding="utf-8")
                script = "set -e\n" + funcs + r"""
DISTRO=linux OS=linux NODE_VERSION=22 HAS_NODE=true INSTALL_MINIMAL=false HERMES_HOME="$HOME/.hermes"
log_info() { :; }; log_warn() { printf 'WARN: %s\n' "$*"; }; log_success() { printf 'SUCCESS: %s\n' "$*"; }
uname() { echo x86_64; }; mktemp() { command mktemp -d "$TMPDIR/node.XXXXXXXX"; }
curl() { [ "$3" = "-o" ] && : > "$4" || echo "node-v22.14.0-linux-x64.tar.xz"; }
tar() { mkdir -p "$4/node-v22.14.0-linux-x64/bin"; cp "$PAYLOAD_FILE" "$4/node-v22.14.0-linux-x64/bin/node"; chmod +x "$4/node-v22.14.0-linux-x64/bin/node"; }
npm() { echo "UNEXPECTED_NPM"; exit 91; }; npx() { echo "UNEXPECTED_NPX"; exit 92; }
install_node; install_node_deps; printf 'state=%s|%s\n' "$HAS_NODE" "$npm_config_registry"
"""
                env = {"HOME": directory, "PATH": os.environ["PATH"], "TMPDIR": str(tmp_dir), "INSTALL_DIR": str(project),
                       "NPM_REGISTRY": "https://mirror.example.invalid/", "npm_config_registry": "https://caller.example.invalid/", "PAYLOAD_FILE": str(payload_file)}
                result = subprocess.run(["bash", "-c", script], cwd=home, env=env, text=True, capture_output=True, timeout=10, check=False)
                self.assertEqual(result.returncode, 0, f"install_node+install_node_deps aborted under set -e:\n{result.stdout}\n{result.stderr}")
                self.assertIn("state=false|https://caller.example.invalid/", result.stdout)
                self.assertNotIn("UNEXPECTED_NPM", result.stdout)
                self.assertFalse((home / ".local/bin/node").exists(), "unusable extracted node must not be linked into ~/.local/bin")
