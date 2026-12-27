#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Exercise the documented ECS disk inventory without calling cloud services."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

DOC = Path(__file__).resolve().parents[1] / "system-admin/backup-restore/references/aliyun-snapshot.md"

# The CLI returns one page by default. Its pager merges the nested array
# before the shell can display a plan or request any snapshots.
STUBS = r"""
curl() {
    case "$*" in
        *region-id) echo cn-hangzhou ;;
        *instance-id) echo i-local ;;
        *) return 1 ;;
    esac
}
aliyun() {
    case "$2" in
        DescribeDisks)
            [[ " $* " == *" --InstanceId i-local "* ]] || return 6
            if [[ " $* " == *" --MaxResults "* && " $* " == *" --pager path=Disks.Disk "* ]]; then
                printf '%s\n' "$PAGES"
                return "$STATUS"
            fi
            printf '%s\n' "$FIRST"
            ;;
        CreateSnapshot)
            while [[ "$1" != --DiskId ]]; do shift; done
            echo "$2" >> calls
            echo '{"SnapshotId":"s-test"}'
            ;;
        *) return 8 ;;
    esac
}
"""


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "requires Bash")
class SnapshotInventoryTests(unittest.TestCase):
    def run_batch(self, ids, answer="y", status=0):
        def response(values):
            return json.dumps({"Disks": {"Disk": [{"DiskId": key} for key in values] or None}})

        section = DOC.read_text(encoding="utf-8").split("### 批量备份实例所有云盘\n", 1)[1]
        script = section.split("```bash\n", 1)[1].split("```", 1)[0]
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp) / "calls"
            calls.touch()
            result = subprocess.run(
                ["bash", "-c", STUBS + script],
                cwd=tmp,
                input=answer + "\n",
                capture_output=True,
                text=True,
                timeout=10,
                env=dict(
                    HOME=tmp,
                    PATH=os.environ["PATH"],
                    REGION="cn-hangzhou",
                    INSTANCE_ID="i-local",
                    FIRST=response(ids[:10]),
                    PAGES=response(ids),
                    STATUS=str(status),
                ),
            )
            return result, calls.read_text().splitlines()

    def test_full_inventory_is_shown_before_confirmation(self):
        ids = [f"d-{n}" for n in range(51)]
        cancelled, calls = self.run_batch(ids, answer="n")
        self.assertEqual(cancelled.returncode, 0, cancelled.stderr)
        self.assertIn("d-50", cancelled.stdout.splitlines())
        self.assertEqual(calls, [])
        confirmed, calls = self.run_batch(ids)
        self.assertEqual(confirmed.returncode, 0, confirmed.stderr)
        self.assertEqual(calls, ids)

    def test_failed_page_or_invalid_inventory_never_starts_a_snapshot(self):
        cases = [(["d-1"], 1), (["d-1", "d-1"], 0), (["d-1", ""], 0), (["d-1 d-2"], 0)]
        for ids, status in cases:
            with self.subTest(ids=ids, status=status):
                result, calls = self.run_batch(ids, status=status)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(calls, [])

    def test_empty_inventory_has_no_targets(self):
        result, calls = self.run_batch([])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
