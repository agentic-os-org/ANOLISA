# SPDX-License-Identifier: Apache-2.0
"""Keep the probed uv executable usable after entering the Hermes checkout."""

import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"


def write_executable(path: Path, body: str) -> None:
    path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    path.chmod(0o755)


class HermesRelativeUvTest(unittest.TestCase):
    def test_existing_uv_on_relative_path(self) -> None:
        self.check_install(download=False)

    def test_newly_installed_uv_on_relative_path(self) -> None:
        self.check_install(download=True)

    def check_install(self, download: bool) -> None:
        source = SCRIPT.read_text(encoding="utf-8")
        # Reproduce the directory change between discovery and package setup
        # without cloning a repository or invoking a real package manager.
        harness = source[: source.index("\nmain() {")] + """
DISTRO=macos
PYTHON_PATH=false
install_uv
cd "$INSTALL_DIR"
install_python_packages
"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tools = root / "uv tools"
            tools.mkdir()
            (root / "checkout").mkdir()
            write_executable(
                tools / ("staged" if download else "uv"),
                'case "$1" in\n'
                '  --version) echo "uv 0.9.4" ;;\n'
                '  pip) echo "probed uv ran $1 $2 in ${PWD##*/}" ;;\n'
                "  *) exit 1 ;;\nesac",
            )
            if download:
                (tools / "sh").symlink_to("/bin/sh")
                write_executable(
                    tools / "curl", """echo '/bin/mv "uv tools/staged" "uv tools/uv"'"""
                )

            result = subprocess.run(
                ["/bin/bash", "-s", "--", "--no-venv", "--dir", "checkout"],
                input=harness,
                cwd=directory,
                env={"HOME": directory, "PATH": tools.name, "LC_ALL": "C"},
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                encoding="utf-8",
                timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("probed uv ran pip install in checkout", result.stdout)
            self.assertNotIn("falling back to pip", result.stdout)


if __name__ == "__main__":
    unittest.main()
