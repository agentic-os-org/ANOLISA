# SPDX-License-Identifier: Apache-2.0
"""Match PATH entries literally when deciding whether to update shell configs."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"


class HermesPathExactMatchTest(unittest.TestCase):
    def _run_setup_path(self, home: Path, path_value: str) -> tuple[str, str]:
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


if __name__ == "__main__":
    unittest.main()
