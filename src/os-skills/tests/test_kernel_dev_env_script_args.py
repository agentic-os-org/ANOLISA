# SPDX-License-Identifier: Apache-2.0
"""Exercise kernel-dev argument handling without detecting or modifying the host."""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "devops" / "kernel-dev" / "scripts"
BASH = shutil.which("bash")


@unittest.skipUnless(BASH, "requires bash")
class TestEnvScriptArgs(unittest.TestCase):
    def test_arguments_before_system_detection(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            # The first original probe is uname. Make it the only external command:
            # even the no-argument control cannot proceed to package management.
            probe = Path(temp) / "uname"
            probe.write_text("#!/bin/sh\nprintf 'uname called\\n' >&2\nexit 73\n")
            probe.chmod(0o755)
            for name in ("setup.sh", "check-env.sh"):
                for args in (
                    (), ("-h",), ("--help",), ("--invalid",), ("file",),
                    ("--help", "extra"), ("extra", "-h"),
                ):
                    with self.subTest(script=name, args=args):
                        result = subprocess.run(
                            [BASH, str(SCRIPTS / name), *args],
                            cwd=temp,
                            env={"PATH": temp, "LC_ALL": "C"},
                            capture_output=True,
                            text=True,
                            timeout=5,
                            check=False,
                        )
                        if not args:
                            self.assertEqual(result.returncode, 73)
                            self.assertEqual(result.stderr, "uname called\n")
                        elif args in (("-h",), ("--help",)):
                            self.assertEqual(result.returncode, 0)
                            self.assertIn(f"Usage: {name}", result.stdout)
                            self.assertNotIn("====", result.stdout)
                            self.assertEqual(result.stderr, "")
                        else:
                            self.assertEqual(result.returncode, 2)
                            self.assertIn(f"Usage: {name}", result.stderr)
                            self.assertNotIn("uname called", result.stderr)
                            self.assertEqual(result.stdout, "")
