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
# Keep mktemp inside the fixture even when its default ignores TMPDIR.
mktemp() { command mktemp "$@" "$TMPDIR/work.XXXXXXXX"; }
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


def _block(heading):
    section = GUIDE.split(f"## {heading}\n", 1)[1]
    return section.split("```bash\n", 1)[1].split("```", 1)[0]


def _run(script, tmp, event, *args):
    return subprocess.run(
        ["bash", "-c", HARNESS + script, "deploy.sh", *args],
        cwd=tmp,
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
        env={"PATH": os.environ["PATH"], "TMPDIR": tmp, "EVENT": event},
    )


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "requires Bash")
class ShellCleanupTests(unittest.TestCase):
    def run_examples(self, event, expected):
        for heading in ("退出时清理", "完整脚本模板"):
            with self.subTest(heading=heading, event=event), tempfile.TemporaryDirectory() as tmp:
                script = _block(heading)
                if heading == "退出时清理":
                    script += "\nrsync\n"
                result = _run(script, tmp, event, "example.invalid")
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

    def test_deploy_arguments(self):
        host = "example.invalid"
        for heading in ("参数解析", "完整脚本模板"):
            script = _block(heading)
            if heading == "参数解析":
                script += "\n" + _block("试运行模式")
            # The rsync stub returns 23 if the template attempts a deployment.
            for args, expected in (
                ([host, "-d"], 1),
                (["-e", "-d", host], 1),
                (["-e", "", host], 1),
                ([host, "other.invalid"], 1),
                ([], 1),
                ([""], 1),
                (["--", "-d"], 1),
                (["-e", "staging", "-d", "--", host], 0),
                ([host], 23),
            ):
                with self.subTest(heading=heading, args=args):
                    with tempfile.TemporaryDirectory() as tmp:
                        result = _run(script, tmp, "failure", *args)
                    self.assertEqual(result.returncode, expected, result.stderr)
                    if expected == 1:
                        self.assertIn("用法", result.stdout)
                        self.assertNotIn("cleanup", result.stdout)
                    elif expected == 0:
                        self.assertIn("[试运行] rsync", result.stdout)
