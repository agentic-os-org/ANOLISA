# SPDX-License-Identifier: Apache-2.0
"""Match PATH entries literally when deciding whether to update shell configs."""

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
BASH = shutil.which("bash") or "/bin/bash"


class HermesPathExactMatchTest(unittest.TestCase):
    def _run_setup_path(self, home: Path, path_value: str, extra_env: dict[str, str] | None = None) -> tuple[str, str]:
        source = SCRIPT.read_text(encoding="utf-8")
        helper_start = source.index("is_termux() {")
        helper_end = source.index(
            "\n# ============================================================================\n# System detection"
        )
        helpers = source[helper_start:helper_end]
        setup_start = source.index("setup_path() {")
        setup_function = source[setup_start : source.index("\n}", setup_start) + 2]
        bashrc = home / ".bashrc"
        bashrc.write_text("# existing bashrc\n", encoding="utf-8")
        hermes_bin = home / "app" / "venv" / "bin" / "hermes"
        hermes_bin.parent.mkdir(parents=True)
        hermes_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        hermes_bin.chmod(0o755)
        script = r"""
set -e
log_info() { echo "INFO: $*"; }
log_warn() { echo "WARN: $*"; }
log_success() { echo "SUCCESS: $*"; }
"""
        script += helpers + "\n" + setup_function + "\nsetup_path\n"
        env = {
            "HOME": str(home),
            "SHELL": "/bin/bash",
            "PATH": path_value,
            "INSTALL_DIR": str(home / "app"),
            "USE_VENV": "true",
            "DISTRO": "ubuntu",
        }
        if extra_env:
            env.update(extra_env)
        result = subprocess.run(
            [BASH, "-c", script],
            cwd=home,
            env=env,
            text=True,
            capture_output=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout, bashrc.read_text(encoding="utf-8")

    def test_regex_wildcard_in_path_does_not_skip_update(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            # `.` in `.local/bin` must not match `Xlocal/bin`.
            output, bashrc = self._run_setup_path(
                home, f"{home}/Xlocal/bin:{os.environ['PATH']}"
            )
        self.assertNotIn("already on PATH", output)
        self.assertIn('export PATH="$HOME/.local/bin:$PATH"', bashrc)

    def test_exact_entry_is_still_recognized(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            output, bashrc = self._run_setup_path(
                home, f"{home}/.local/bin:{os.environ['PATH']}"
            )
        self.assertIn("already on PATH", output)
        self.assertEqual(bashrc, "# existing bashrc\n")

    def test_install_node_only_prepends_managed_bin_after_successful_probe(self) -> None:
        source = SCRIPT.read_text(encoding="utf-8")
        start = source.index("install_node() {")
        function = source[start : source.index("\n}", start) + 2]
        for label, payload, expect_prepended in (
            ("broken_binary", "#!/bin/sh\nexit 127\n", False), ("empty_output", "#!/bin/sh\nprintf '   \\r\\n'\n", False), ("healthy_binary", "#!/bin/sh\necho v22.14.0\n", True),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as directory:
                home, tmp_dir, base_path = Path(directory), Path(directory) / "tmp", os.environ["PATH"]
                tmp_dir.mkdir()
                payload_file = home / "node_stub.sh"
                payload_file.write_text(payload, encoding="utf-8")
                script = "set -e\n" + function + r"""
DISTRO=linux OS=linux NODE_VERSION=22 HAS_NODE=false HERMES_HOME="$HOME/.hermes"
log_info() { :; }; log_warn() { :; }; log_success() { :; }
uname() { echo x86_64; }; mktemp() { command mktemp -d "$TMPDIR/node.XXXXXXXX"; }
curl() { [ "$3" = "-o" ] && : > "$4" || echo "node-v22.14.0-linux-x64.tar.xz"; }
tar() { mkdir -p "$4/node-v22.14.0-linux-x64/bin"; cp "$PAYLOAD_FILE" "$4/node-v22.14.0-linux-x64/bin/node"; chmod +x "$4/node-v22.14.0-linux-x64/bin/node"; }
install_node; printf 'HAS_NODE=%s\nPATH=%s\n' "$HAS_NODE" "$PATH"
"""
                env = {"HOME": directory, "PATH": base_path, "TMPDIR": str(tmp_dir), "PAYLOAD_FILE": str(payload_file)}
                result = subprocess.run(["bash", "-c", script], cwd=home, env=env, text=True, capture_output=True, timeout=10, check=False)
                self.assertEqual(result.returncode, 0, f"install_node() exited non-zero:\n{result.stdout}\n{result.stderr}")
                lines = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
                expected_path = f"{home / '.hermes/node/bin'}:{base_path}" if expect_prepended else base_path
                self.assertEqual(lines.get("HAS_NODE"), "true" if expect_prepended else "false", result.stdout)
                self.assertEqual(lines.get("PATH"), expected_path, "managed node bin PATH mutation did not match probe outcome")
                self.assertEqual((home / ".local/bin").exists(), expect_prepended, "~/.local/bin creation did not match probe outcome")

    def test_no_venv_python_sibling_still_enforces_exact_path_matching(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory).resolve()
            tool_bin = home / "tools"
            tool_bin.mkdir()
            for util in ("dirname", "mkdir", "ln", "tr", "grep", "basename", "touch"):
                os.symlink(shutil.which(util) or "", tool_bin / util)
            py_dir = home / "managed-py" / "bin"
            py_dir.mkdir(parents=True)
            for name in ("python3", "hermes"):
                (py_dir / name).write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                (py_dir / name).chmod(0o755)
            output, bashrc = self._run_setup_path(
                home, f"{home}/Xlocal/bin:{tool_bin}",
                extra_env={"USE_VENV": "false", "PYTHON_PATH": str(py_dir / "python3")},
            )
            self.assertEqual((home / ".local" / "bin" / "hermes").resolve(), py_dir / "hermes")
        self.assertNotIn("already on PATH", output)
        self.assertIn('export PATH="$HOME/.local/bin:$PATH"', bashrc)


if __name__ == "__main__":
    unittest.main()
