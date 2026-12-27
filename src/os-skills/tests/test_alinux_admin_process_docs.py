# SPDX-License-Identifier: Apache-2.0
"""Check the process-monitoring examples without inspecting or signalling host processes."""

import re
import shlex
import shutil
import subprocess
import unittest
from pathlib import Path

GUIDE = Path(__file__).resolve().parents[1] / "system-admin/alinux-admin/SKILL.md"
SECTION = GUIDE.read_text(encoding="utf-8").split("### 监控进程\n", 1)[1].split("\n### ", 1)[0]
BLOCKS = re.findall(r"```bash\n(.*?)```", SECTION, re.S)
LINES = [line.strip() for block in BLOCKS for line in block.splitlines()]


class ProcessMonitoringDocsTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("bash"), "requires Bash")
    def test_only_inspect_a_single_confirmed_pid(self):
        block = next(block for block in BLOCKS if "smaps_rollup" in block)
        self.assertNotIn("kill", block)
        stubs = """
ps() { [[ $1 == -p && $2 == 321 ]]; }
lsof() { echo "lsof $*"; }
grep() { echo "grep $*"; }
cat() { echo "cat $*"; }
"""
        for pid in ("", "0", "-1", "321,322", "missing", "322", "321"):
            with self.subTest(pid=pid):
                result = subprocess.run(
                    [shutil.which("bash"), "-uc", stubs + block],
                    env={"PATH": "", "pid": pid},
                    capture_output=True, text=True, timeout=5,
                )
                if pid == "321":
                    self.assertIn("-p 321", result.stdout)
                    self.assertIn("/proc/321/status", result.stdout)
                    self.assertIn("/proc/321/smaps_rollup", result.stdout)
                else:
                    self.assertEqual(result.stdout, "")
                    self.assertIn("PID", result.stderr)

    def test_socket_query_intersects_the_pid_and_network_filters(self):
        queries = [
            shlex.split(line, comments=True) for line in LINES
            if line.startswith("lsof ") and "$pid" in line and "-i" in line
        ]
        self.assertEqual(len(queries), 1)
        args = queries[0]
        self.assertEqual(args[args.index("-p") + 1], "$pid")
        self.assertIn("-i", args)
        self.assertIn("-a", args)

    @unittest.skipUnless(shutil.which("awk"), "requires awk")
    def test_zombie_filter_keeps_stat_modifiers_and_ignores_command_text(self):
        command, pipeline = next(
            line.split("|", 1) for line in LINES if line.startswith("ps ") and "awk" in line
        )
        self.assertIn("pid=,ppid=,stat=,comm=", command)
        result = subprocess.run(
            shlex.split(pipeline, comments=True),
            input="10 1 Z worker\n11 1 Zs leader\n12 1 Z+ foreground\n13 1 S Z\n",
            capture_output=True, text=True, check=True, timeout=5,
        )
        self.assertEqual([line.split()[0] for line in result.stdout.splitlines()], ["10", "11", "12"])

    def test_monitoring_does_not_signal_a_process_group(self):
        for block in BLOCKS:
            self.assertNotRegex(block, r"(?m)^\s*(?:sudo\s+)?kill\s")


if __name__ == "__main__":
    unittest.main()
