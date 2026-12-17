# SPDX-License-Identifier: Apache-2.0
"""Verify install-claude-code.sh handles -h/--help without starting installation."""

import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-claude-code/scripts/install-claude-code.sh"


class InstallClaudeCodeHelpTest(unittest.TestCase):
    def test_help_flags_exit_zero_without_running_installer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            sentinel = root / "invoked.log"

            for cmd_name in ("dnf", "sudo", "curl", "npm", "rpm"):
                stub = bin_dir / cmd_name
                stub.write_text(
                    f"#!/bin/sh\necho {cmd_name} >> '{sentinel}'\nexit 99\n",
                    encoding="utf-8",
                )
                stub.chmod(stat.S_IRWXU)

            for flag in ("--help", "-h"):
                with self.subTest(flag=flag):
                    res = subprocess.run(
                        ["/bin/bash", str(SCRIPT), flag],
                        env={"HOME": str(root), "PATH": f"{bin_dir}:/usr/bin:/bin"},
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        timeout=10,
                        check=False,
                    )
                    self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
                    self.assertIn("Usage: install-claude-code.sh", res.stdout)
                    self.assertIn("--config", res.stdout)
                    self.assertIn("--skip-tokenless", res.stdout)
                    self.assertFalse(
                        sentinel.exists(),
                        f"Installer commands were invoked for {flag}: "
                        + (sentinel.read_text(encoding="utf-8") if sentinel.exists() else ""),
                    )


if __name__ == "__main__":
    unittest.main()
