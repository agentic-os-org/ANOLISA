#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression test for CDPATH handling in install-claude-code.sh adapter discovery."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "install-claude-code"
    / "scripts"
    / "install-claude-code.sh"
)


class InstallClaudeCodeCdpathTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bash = shutil.which("bash")
        if not cls.bash:
            raise unittest.SkipTest("bash not available")

    def test_find_tokenless_adapter_dir_ignores_cdpath(self) -> None:
        source = SCRIPT.read_text(encoding="utf-8")
        match = re.search(r"^find_tokenless_adapter_dir\(\) \{.*?^\}", source, re.M | re.S)
        self.assertIsNotNone(match, "missing find_tokenless_adapter_dir")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            script_dir = root / "src/os-skills/ai/install-claude-code/scripts"
            script_dir.mkdir(parents=True)
            adapter_dir = root / "src/tokenless/adapters/tokenless"
            adapter_dir.mkdir(parents=True)
            (adapter_dir / "manifest.json").write_text("{}\n", encoding="utf-8")

            harness = script_dir / "probe.sh"
            harness.write_text(
                "#!/usr/bin/env bash\nset -euo pipefail\n"
                + match.group(0)
                + '\nfind_tokenless_adapter_dir\n',
                encoding="utf-8",
            )
            harness.chmod(0o755)

            env = {
                "HOME": str(root / "empty-home"),
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "CDPATH": ".",
            }
            result = subprocess.run(
                [self.bash, "scripts/probe.sh"],
                cwd=script_dir.parent,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(Path(result.stdout.strip()).resolve(), adapter_dir)


if __name__ == "__main__":
    unittest.main()
