# SPDX-License-Identifier: Apache-2.0
"""Verify check_node() probes PATH and Hermes-managed node binaries before trusting them."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"


def _write_executable(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(0o755)


def _populate_minimal_bin(bindir: Path, tools: tuple[str, ...] = ("sh",)) -> None:
    bindir.mkdir(parents=True, exist_ok=True)
    for tool in tools:
        resolved = shutil.which(tool)
        if resolved and not (bindir / tool).exists():
            (bindir / tool).symlink_to(resolved)


@unittest.skipUnless(os.name == "posix" and Path("/bin/bash").is_file(), "POSIX bash required")
class HermesCheckNodeProbeTest(unittest.TestCase):
    def _run_check_node(
        self, *, path_node_body: str | None = None, managed_node_body: str | None = None,
        distro: str = "ubuntu", hermes_home_name: str = ".hermes", initial_has_node: str = "false",
    ) -> tuple[subprocess.CompletedProcess[str], dict[str, str], Path, Path]:
        source = SCRIPT.read_text(encoding="utf-8")
        check_node_fn = source[source.index("check_node() {") : source.index("\n}", source.index("check_node() {")) + 2]
        with tempfile.TemporaryDirectory(prefix="hermes-check-node-") as directory:
            root, home, bindir = Path(directory), Path(directory) / "home", Path(directory) / "bin"
            hermes_home = home / hermes_home_name
            home.mkdir(parents=True, exist_ok=True)
            _populate_minimal_bin(bindir)
            if path_node_body is not None:
                _write_executable(bindir / "node", path_node_body)
            if managed_node_body is not None:
                _write_executable(hermes_home / "node/bin/node", managed_node_body)
            harness = (
                'set -e\nlog_info() { printf "INFO: %s\\n" "$*"; }; log_warn() { printf "WARN: %s\\n" "$*"; }\n'
                'log_success() { printf "SUCCESS: %s\\n" "$*"; }; log_error() { printf "ERROR: %s\\n" "$*"; }\n'
                'INSTALL_NODE_CALLED=no; install_node() { INSTALL_NODE_CALLED=yes; printf "INSTALL_NODE_INVOKED\\n"; }\n'
                f"{check_node_fn}\ncheck_node\n"
                'printf "STATE:HAS_NODE=%s\\nSTATE:INSTALL_NODE_CALLED=%s\\nSTATE:PATH=%s\\nSTATE:NODE_CMD=%s\\n" '
                '"${HAS_NODE:-}" "$INSTALL_NODE_CALLED" "$PATH" "$(command -v node 2>/dev/null || true)"\n'
            )
            env = {"HOME": str(home), "HERMES_HOME": str(hermes_home), "PATH": str(bindir), "DISTRO": distro, "NODE_VERSION": "22", "HAS_NODE": initial_has_node, "LC_ALL": "C"}
            result = subprocess.run(["/bin/bash", "-c", harness], cwd=root, env=env, capture_output=True, text=True, timeout=10, check=False)
            state = dict(line[6:].split("=", 1) for line in result.stdout.splitlines() if line.startswith("STATE:"))
            return result, state, bindir, hermes_home

    def test_broken_path_node_falls_through_to_healthy_managed_node(self) -> None:
        for label, shim_body, home_name in (
            ("nonzero_exit", 'echo "shim: node runtime missing" >&2\nexit 127\n', ".hermes"),
            ("empty_stdout", "exit 0\n", ".hermes"),
            ("whitespace_stdout", 'printf "   \\t\\r\\n"\nexit 0\n', "hermes home with spaces"),
        ):
            with self.subTest(case=label):
                result, state, bindir, hermes_home = self._run_check_node(path_node_body=shim_body, managed_node_body='printf "  v22.14.0  \\r\\n"\n', hermes_home_name=home_name)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("WARN: Node.js on PATH is unusable", result.stdout)
                self.assertIn("SUCCESS: Node.js v22.14.0 found (Hermes-managed)", result.stdout)
                self.assertEqual((state.get("HAS_NODE"), state.get("INSTALL_NODE_CALLED"), state.get("PATH"), state.get("NODE_CMD")), ("true", "no", f"{hermes_home / 'node/bin'}:{bindir}", str(hermes_home / "node/bin/node")))

    def test_broken_path_node_without_managed_node_falls_through_to_install_node(self) -> None:
        for label, distro, shim_body, expected_log in (
            ("ubuntu_nonzero", "ubuntu", 'echo "broken shim" >&2\nexit 1\n', "installing Node.js 22 LTS"),
            ("ubuntu_empty", "ubuntu", "exit 0\n", "installing Node.js 22 LTS"),
            ("termux_nonzero", "termux", 'echo "missing lib" >&2\nexit 127\n', "installing Node.js via pkg"),
        ):
            with self.subTest(case=label):
                result, state, bindir, _ = self._run_check_node(path_node_body=shim_body, managed_node_body=None, distro=distro, initial_has_node="true")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("WARN: Node.js on PATH is unusable", result.stdout)
                self.assertIn(expected_log, result.stdout)
                self.assertNotIn("SUCCESS: Node.js", result.stdout)
                self.assertEqual((state.get("HAS_NODE"), state.get("INSTALL_NODE_CALLED"), state.get("PATH")), ("false", "yes", str(bindir)))

    def test_broken_managed_node_does_not_mutate_path_and_falls_through(self) -> None:
        for label, path_body, managed_body in (
            ("nonzero_exit_no_path_node", None, 'echo "Exec format error" >&2\nexit 126\n'),
            ("empty_stdout_no_path_node", None, "exit 0\n"),
            ("whitespace_stdout_with_broken_path_node", "exit 2\n", 'printf " \\t\\n"\nexit 0\n'),
        ):
            with self.subTest(case=label):
                result, state, bindir, hermes_home = self._run_check_node(path_node_body=path_body, managed_node_body=managed_body, initial_has_node="true")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("WARN: Hermes-managed Node.js", result.stdout)
                self.assertNotIn("SUCCESS: Node.js", result.stdout)
                self.assertEqual((state.get("HAS_NODE"), state.get("INSTALL_NODE_CALLED"), state.get("PATH")), ("false", "yes", str(bindir)))
                self.assertNotIn(str(hermes_home / "node/bin"), state.get("PATH", ""))

    def test_healthy_path_and_managed_node_preserve_expected_behavior(self) -> None:
        for label, path_body, expected_ver in (("standard", 'echo "v22.14.0"\n', "v22.14.0"), ("padded_multiline", 'printf "  v20.18.1 \\r\\nextra\\n"\n', "v20.18.1")):
            with self.subTest(case=f"path_{label}"):
                result, state, bindir, _ = self._run_check_node(path_node_body=path_body, managed_node_body='echo "unexpected probe" >&2\nexit 99\n')
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(f"SUCCESS: Node.js {expected_ver} found", result.stdout)
                self.assertNotIn("Hermes-managed", result.stdout)
                self.assertNotIn("WARN:", result.stdout)
                self.assertEqual((state.get("HAS_NODE"), state.get("INSTALL_NODE_CALLED"), state.get("PATH")), ("true", "no", str(bindir)))
        result, state, bindir, hermes_home = self._run_check_node(path_node_body=None, managed_node_body='echo "v22.15.0"\n', hermes_home_name="custom hermes")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("SUCCESS: Node.js v22.15.0 found (Hermes-managed)", result.stdout)
        self.assertNotIn("WARN:", result.stdout)
        self.assertEqual((state.get("HAS_NODE"), state.get("INSTALL_NODE_CALLED"), state.get("PATH"), state.get("NODE_CMD")), ("true", "no", f"{hermes_home / 'node/bin'}:{bindir}", str(hermes_home / "node/bin/node")))

    def test_full_script_entrypoint_recovers_from_broken_path_node_via_managed_runtime(self) -> None:
        with tempfile.TemporaryDirectory(prefix="hermes-node-main-") as directory:
            root, home, bindir, hermes_home = Path(directory), Path(directory) / "home", Path(directory) / "bin", Path(directory) / "home/.hermes"
            home.mkdir(parents=True, exist_ok=True)
            _populate_minimal_bin(bindir, tools=("sh", "awk"))
            for path, body in (
                (bindir / "uname", "echo Darwin\n"), (bindir / "git", 'echo "git version 2.45.0"\n'), (home / "bin-python", 'echo "Python 3.11.9"\n'),
                (bindir / "uv", 'if [ "$1" = "python" ] && [ "$2" = "find" ]; then echo "$HOME/bin-python"; else echo "uv 0.8.0"; fi\n'),
                (bindir / "node", 'echo "broken shim on PATH" >&2\nexit 127\n'), (hermes_home / "node/bin/node", 'echo "v22.16.0"\n'),
            ):
                _write_executable(path, body)
            bash_env = root / "bash-env"
            bash_env.write_text('set -T\ntrap \'if [[ "$BASH_COMMAND" == install_system_packages ]]; then printf "ENTRYPOINT_STATE:HAS_NODE=%s|NODE=%s\\n" "$HAS_NODE" "$(command -v node)"; exit 0; fi\' DEBUG\n', encoding="utf-8")
            result = subprocess.run(["/bin/bash", str(SCRIPT), "--skip-tokenless"], cwd=root, env={"BASH_ENV": str(bash_env), "HOME": str(home), "HERMES_HOME": str(hermes_home), "PATH": str(bindir), "LC_ALL": "C"}, capture_output=True, text=True, timeout=10, check=False)
            combined = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, combined)
            self.assertIn("Node.js on PATH is unusable", combined)
            self.assertIn("Node.js v22.16.0 found (Hermes-managed)", combined)
            self.assertIn(f"ENTRYPOINT_STATE:HAS_NODE=true|NODE={hermes_home / 'node/bin/node'}", combined)

    def test_managed_runtime_activated_by_check_node_drives_playwright_status(self) -> None:
        source = SCRIPT.read_text(encoding="utf-8")
        check_fn = source[source.index("check_node() {") : source.index("\n}", source.index("check_node() {")) + 2]
        deps_fn = source[source.index("install_node_deps() {") : source.index("\n}", source.index("install_node_deps() {")) + 2]
        for distro, npx_exit in (("ubuntu", 1), ("macos", 1), ("macos", 0)):
            with self.subTest(distro=distro, npx_exit=npx_exit), tempfile.TemporaryDirectory(prefix="hermes-managed-pw-") as directory:
                root, home, bindir, project = Path(directory), Path(directory) / "home", Path(directory) / "bin", Path(directory) / "app"
                managed_bin = home / ".hermes/node/bin"
                _populate_minimal_bin(bindir)
                project.mkdir(parents=True, exist_ok=True)
                (project / "package.json").write_text("{}\n", encoding="utf-8")
                _write_executable(bindir / "node", 'echo "broken path node" >&2\nexit 127\n')
                _write_executable(managed_bin / "node", 'echo "v22.15.0"\n')
                _write_executable(managed_bin / "npm", "exit 0\n")
                _write_executable(managed_bin / "npx", f"exit {npx_exit}\n")
                harness = (
                    'set -e\nlog_info() { printf "INFO: %s\\n" "$*"; }; log_warn() { printf "WARN: %s\\n" "$*"; }\n'
                    'log_success() { printf "SUCCESS: %s\\n" "$*"; }; install_node() { HAS_NODE=false; }\n'
                    f"{check_fn}\n{deps_fn}\ncheck_node\ninstall_node_deps\n"
                )
                env = {"HOME": str(home), "HERMES_HOME": str(home / ".hermes"), "PATH": str(bindir), "INSTALL_DIR": str(project), "INSTALL_MINIMAL": "false", "DISTRO": distro, "NODE_VERSION": "22", "HAS_NODE": "false", "NPM_REGISTRY": "https://mirror.example.invalid/", "LC_ALL": "C"}
                result = subprocess.run(["/bin/bash", "-c", harness], cwd=root, env=env, capture_output=True, text=True, timeout=10, check=False)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("SUCCESS: Node.js v22.15.0 found (Hermes-managed)", result.stdout)
                self.assertEqual("SUCCESS: Browser engine setup complete" in result.stdout, npx_exit == 0)
                self.assertEqual("WARN: Playwright browser installation failed" in result.stdout, npx_exit != 0)


if __name__ == "__main__":
    unittest.main()
