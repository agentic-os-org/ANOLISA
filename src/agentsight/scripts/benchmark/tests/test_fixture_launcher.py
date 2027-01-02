"""Exercise the generated executable even in a space-free checkout."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from fixture_launcher import python_launcher


@unittest.skipUnless(os.name == "posix", "fixtures are POSIX executables")
class FixtureLauncherTests(unittest.TestCase):
    def test_keeps_interpreter_and_argument_boundaries(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            python = root / "test python"
            python.symlink_to(sys.executable)
            script = root / "test analyzer"
            script.write_text(
                python_launcher(str(python))
                + "import json, sys\nprint(json.dumps([sys.executable, *sys.argv]))\n",
                encoding="utf-8",
            )
            script.chmod(0o700)
            args = ["one argument", "", "a'b", "$HOME"]
            output = subprocess.check_output([script, *args], timeout=10)
            self.assertEqual(json.loads(output), [str(python), str(script), *args])
