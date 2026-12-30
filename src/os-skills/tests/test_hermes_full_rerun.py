# SPDX-License-Identifier: Apache-2.0
"""Exercise Hermes' Python dependency steps without cloning or installing."""

import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"


class HermesFullRerunTest(unittest.TestCase):
    def rerun(
        self, *options: str, distro: str = "test", uv_rc: int = 0, upgrade_rc: int = 0
    ) -> list[str]:
        source = SCRIPT.read_text(encoding="utf-8")
        # Use the real option parser and only the steps that reuse the venv.
        script = source[: source.index("# Helper functions")]
        script += "VENV_DEPS_OK=false\nVENV_REFRESH_REQUIRED=false\n"
        for name in (
            "can_reuse_venv",
            "can_rebuild_venv",
            "check_venv_deps_satisfied",
            "setup_venv",
            "install_deps",
            "install_python_packages",
        ):
            start = source.index(f"{name}() {{")
            script += source[start : source.index("\n}", start) + 2] + "\n"
        script += rf"""
log_info() {{ :; }}
log_warn() {{ echo "WARN: $*"; }}
log_success() {{ :; }}
uv() {{
    [[ "$VIRTUAL_ENV" == "$INSTALL_DIR/venv" ]] || exit 11
    [[ "$1 $2 $3" == "pip install -e" ]] || exit 12
    [[ "$*" == *" --python $VIRTUAL_ENV/bin/python"* ]] || exit 13
    echo "$4"
    return {uv_rc}
}}
UV_CMD=uv
setup_venv
install_deps
"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bin_dir = root / "venv/bin"
            bin_dir.mkdir(parents=True)
            (root / "venv/pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
            # A minimal editable install passes both health checks.
            python = bin_dir / "python"
            python.write_text(
                "#!/bin/sh\n"
                'case "$*" in\n'
                '  "-I -c import hermes_cli"|"-I -m pip check") exit 0 ;;\n'
                '  "-m pip install --upgrade "*) echo "UPGRADE: $*"; exit "$UPGRADE_RC" ;;\n'
                '  "-m pip install -e "*) echo "PIP: $*"; exit 0 ;;\n'
                "  *) exit 10 ;;\n"
                "esac\n",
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
                    "UPGRADE_RC": str(upgrade_rc),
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

    def test_full_rerun_falls_back_to_mirror_when_uv_and_pip_upgrade_fail(self) -> None:
        mirror = "https://mirrors.aliyun.com/pypi/simple/"
        self.assertEqual(
            self.rerun("--full", uv_rc=1, upgrade_rc=1),
            [
                ".[all]",
                "WARN: uv pip install failed, falling back to pip...",
                f"UPGRADE: -m pip install --upgrade pip setuptools wheel -i {mirror} -q",
                "WARN: Could not upgrade pip/setuptools/wheel; continuing with existing versions...",
                f"PIP: -m pip install -e .[all] -i {mirror}",
            ],
        )
