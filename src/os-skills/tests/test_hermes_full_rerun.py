# SPDX-License-Identifier: Apache-2.0
"""Exercise Hermes' Python dependency steps without cloning or installing."""

import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"


class HermesFullRerunTest(unittest.TestCase):
    def rerun(self, *options: str, distro: str = "test") -> list[str]:
        source = SCRIPT.read_text(encoding="utf-8")
        # Use the real option parser and only the steps that reuse the venv.
        script = source[: source.index("# Helper functions")]
        script += "VENV_DEPS_OK=false\n"
        for name in (
            "check_venv_deps_satisfied",
            "setup_venv",
            "install_deps",
            "install_python_packages",
        ):
            start = source.index(f"{name}() {{")
            script += source[start : source.index("\n}", start) + 2] + "\n"
        script += r"""
log_info() { :; }
log_warn() { :; }
log_success() { :; }
uv() {
    [[ "$VIRTUAL_ENV" == "$INSTALL_DIR/venv" ]] || exit 11
    [[ "$1 $2 $3" == "pip install -e" ]] || exit 12
    [[ "$*" == *" --python $VIRTUAL_ENV/bin/python"* ]] || exit 13
    echo "$4"
}
UV_CMD=uv
setup_venv
install_deps
"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bin_dir = root / "venv/bin"
            bin_dir.mkdir(parents=True)
            # A minimal editable install passes both health checks.
            python = bin_dir / "python"
            python.write_text(
                "#!/bin/sh\n"
                '[ "$*" = "-c import hermes_cli" ] || [ "$*" = "-m pip check" ]\n',
                encoding="utf-8",
            )
            python.chmod(0o755)
            (bin_dir / "hermes").touch(mode=0o755)
            marker = root / "venv/keep"
            marker.touch()
            result = subprocess.run(
                ["/bin/bash", "-c", script, "install.sh", *options],
                cwd=root,
                env={
                    "HOME": directory,
                    "HERMES_INSTALL_DIR": directory,
                    "DISTRO": distro,
                    "PATH": str(bin_dir),
                },
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertTrue(marker.exists())
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.splitlines()

    def test_full_adds_extras_to_existing_venv(self) -> None:
        self.assertEqual(self.rerun("--full"), [".[all]"])

    def test_default_keeps_fast_path(self) -> None:
        self.assertEqual(self.rerun(), [])

    def test_termux_keeps_fast_path(self) -> None:
        self.assertEqual(self.rerun("--full", distro="termux"), [])
