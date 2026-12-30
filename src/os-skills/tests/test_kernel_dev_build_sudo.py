"""build-kernel.sh must stop when sudo is unavailable and the user is not root."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "devops"
    / "kernel-dev"
    / "scripts"
    / "build-kernel.sh"
)


class TestBuildKernelSudoAvailability(unittest.TestCase):
    def setUp(self) -> None:
        self.bash = shutil.which("bash")
        if not self.bash:
            self.skipTest("bash not available")

    def _script_for_non_root(self, root: Path) -> Path:
        patched = root / "build-kernel.sh"
        text = SCRIPT.read_text(encoding="utf-8").replace(
            'if [ "$EUID" -ne 0 ]; then', "if [ 1 -ne 0 ]; then", 1
        )
        patched.write_text(text, encoding="utf-8")
        shutil.copy(SCRIPT.with_name("packages.sh"), root)
        return patched

    def _bin_without_sudo(self, root: Path) -> Path:
        fake_bin = root / "bin"
        fake_bin.mkdir()
        for tool in ("bash", "dirname", "cut", "grep", "tr", "uname", "nproc"):
            resolved = shutil.which(tool)
            if resolved:
                shutil.copy2(resolved, fake_bin / tool)
        return fake_bin

    def test_missing_sudo_stops_before_system_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            patched = self._script_for_non_root(root)
            fake_bin = self._bin_without_sudo(root)
            proc = subprocess.run(
                [self.bash, str(patched), "status"],
                env={**os.environ, "PATH": str(fake_bin)},
                capture_output=True,
                text=True,
                timeout=60,
            )

            output = proc.stdout + proc.stderr
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("sudo is not available", output)
            self.assertIn("Run this script as root", output)
