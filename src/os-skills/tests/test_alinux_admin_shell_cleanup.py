# SPDX-License-Identifier: Apache-2.0
"""Check the cleanup snippet and the deployment template in a child Bash."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

GUIDE = (Path(__file__).resolve().parents[1] /
         "system-admin/alinux-admin/references/shell-scripting.md").read_text(encoding="utf-8")
HARNESS = """
set -euo pipefail
rm() {
    [[ "${!#}" == "$TMPDIR"/* ]] || exit 99
    echo cleanup
    command rm "$@"
}
rsync() {
    case "$EVENT" in
        INT|TERM) kill -s "$EVENT" "$$" ;;
        failure) return 23 ;;
        success) return 0 ;;
    esac
}
"""


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "requires Bash")
class ShellCleanupTests(unittest.TestCase):
    def run_examples(self, event, expected):
        for heading in ("退出时清理", "完整脚本模板"):
            with self.subTest(heading=heading, event=event), tempfile.TemporaryDirectory() as tmp:
                section = GUIDE.split(f"## {heading}\n", 1)[1]
                script = section.split("```bash\n", 1)[1].split("```", 1)[0]
                if heading == "退出时清理":
                    script += "\nrsync\n"
                result = subprocess.run(
                    ["bash", "-c", HARNESS + script, "deploy.sh", "example.invalid"],
                    cwd=tmp, capture_output=True, text=True, timeout=5,
                    env={"PATH": os.environ["PATH"], "TMPDIR": tmp, "EVENT": event},
                )
                self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
                self.assertEqual(result.stdout.splitlines().count("cleanup"), 1)
                self.assertEqual(list(Path(tmp).iterdir()), [])
                if expected:
                    self.assertNotIn("部署完成", result.stdout)

    def test_signal_status(self):
        self.run_examples("INT", 130)
        self.run_examples("TERM", 143)

    def test_normal_and_failed_commands_keep_their_status(self):
        self.run_examples("success", 0)
        self.run_examples("failure", 23)
