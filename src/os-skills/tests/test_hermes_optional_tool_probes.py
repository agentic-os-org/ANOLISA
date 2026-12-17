# SPDX-License-Identifier: Apache-2.0
"""Verify install-hermes checks exit status when probing optional rg/ffmpeg tools."""

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"


class HermesOptionalToolProbesTest(unittest.TestCase):
    def _run_install_system_packages(self, rg_script: str, ffmpeg_script: str) -> str:
        source = SCRIPT.read_text(encoding="utf-8")
        parts = []
        for name in ("show_manual_install_hint", "install_system_packages"):
            start = source.index(f"{name}() {{")
            parts.append(source[start : source.index("\n}", start) + 2])

        driver = "\n".join(
            [
                "#!/bin/bash",
                "set -e",
                'OS="linux"',
                'DISTRO="unknown"',
                "IS_INTERACTIVE=false",
                "log_info() { echo \"INFO:$*\"; }",
                "log_warn() { echo \"WARN:$*\"; }",
                "log_success() { echo \"OK:$*\"; }",
                "log_error() { echo \"ERR:$*\"; }",
                *parts,
                "install_system_packages",
                'echo "HAS_RIPGREP=$HAS_RIPGREP"',
                'echo "HAS_FFMPEG=$HAS_FFMPEG"',
            ]
        )

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bin_dir = root / "bin"
            bin_dir.mkdir()

            rg_bin = bin_dir / "rg"
            rg_bin.write_text(rg_script, encoding="utf-8")
            rg_bin.chmod(stat.S_IRWXU)

            ffmpeg_bin = bin_dir / "ffmpeg"
            ffmpeg_bin.write_text(ffmpeg_script, encoding="utf-8")
            ffmpeg_bin.chmod(stat.S_IRWXU)

            env = {
                "HOME": directory,
                "PATH": f"{bin_dir}:/usr/bin:/bin",
            }
            res = subprocess.run(
                ["/bin/bash", "-c", driver],
                cwd=root,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
            return res.stdout

    def test_failing_rg_and_ffmpeg_probes_do_not_report_found(self) -> None:
        out = self._run_install_system_packages(
            "#!/bin/sh\nexit 1\n",
            "#!/bin/sh\nexit 1\n",
        )
        self.assertIn("HAS_RIPGREP=false", out)
        self.assertIn("HAS_FFMPEG=false", out)
        self.assertIn("WARN:ripgrep found on PATH but 'rg --version' failed", out)
        self.assertIn("WARN:ffmpeg found on PATH but 'ffmpeg -version' failed", out)

    def test_working_rg_and_ffmpeg_probes_report_found(self) -> None:
        out = self._run_install_system_packages(
            "#!/bin/sh\necho 'ripgrep 14.1.0'\n",
            "#!/bin/sh\necho 'ffmpeg version 6.1.1 Copyright'\n",
        )
        self.assertIn("HAS_RIPGREP=true", out)
        self.assertIn("HAS_FFMPEG=true", out)
        self.assertIn("OK:ripgrep 14.1.0 found", out)
        self.assertIn("OK:ffmpeg 6.1.1 found", out)


if __name__ == "__main__":
    unittest.main()
