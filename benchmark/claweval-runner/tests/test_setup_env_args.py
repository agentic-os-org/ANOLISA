# Copyright 2026 Alibaba Cloud
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""CLI argument handling for ``scripts/setup_env.py``.

Regression: the script matched flags with ``"--check" in sys.argv``, so a typo
such as ``--chek`` fell through to the full setup path, which rewrites the
host's OpenClaw config, installs global npm packages and builds Docker images
while the caller believed it had asked for a read-only check.
"""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "setup_env.py"


class SetupEnvArgsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.empty_bin = self.root / "bin"
        self.empty_bin.mkdir()
        self.home = self.root / "home"
        self.home.mkdir()

    def run_setup(self, *args: str) -> subprocess.CompletedProcess[str]:
        env = {
            "PATH": str(self.empty_bin),
            "HOME": str(self.home),
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUTF8": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        if os.environ.get("SYSTEMROOT"):
            env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def test_unknown_flag_is_rejected_before_setup_runs(self):
        result = self.run_setup("--chek")
        output = result.stdout + result.stderr

        self.assertEqual(result.returncode, 2, output)
        self.assertIn("unrecognized arguments: --chek", output)
        self.assertNotIn("Checking prerequisites", output)

    def test_check_flag_still_reaches_the_read_only_path(self):
        result = self.run_setup("--check")
        output = result.stdout + result.stderr

        self.assertEqual(result.returncode, 1, output)
        self.assertIn("Checking prerequisites", output)

    def test_help_prints_usage(self):
        result = self.run_setup("--help")
        output = result.stdout + result.stderr

        self.assertEqual(result.returncode, 0, output)
        self.assertIn("Usage:", output)


if __name__ == "__main__":
    unittest.main()
