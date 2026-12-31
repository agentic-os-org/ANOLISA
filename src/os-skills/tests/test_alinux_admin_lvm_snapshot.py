# SPDX-License-Identifier: Apache-2.0
"""Run the LVM snapshot restore recipe without touching any devices."""

import re
import shutil
import subprocess
import unittest
from pathlib import Path

GUIDE = (
    Path(__file__).resolve().parents[1]
    / "system-admin/alinux-admin/references/filesystem-management.md"
)
BASH = shutil.which("bash")
LV = "/dev/vg_data/lv_data"
SNAP = "/dev/vg_data/lv_data_snap"
CHECK = f"lvs --noheadings -o lv_device_open {LV} {SNAP}"


@unittest.skipUnless(BASH, "requires bash")
class LvmSnapshotRestoreTests(unittest.TestCase):
    def run_example(self, *, answer=SNAP + "\n", fail="", in_use="", mounted="/mnt/snapshot /mnt/data"):
        section = GUIDE.read_text(encoding="utf-8").split("### LVM 快照", 1)[1]
        section = section.split("\n## ", 1)[0]
        (example,) = [
            block for block in re.findall(r"```bash\n(.*?)```", section, re.S)
            if "lvconvert --merge" in block
        ]
        stub = r"""
PATH=/no-external-commands
mountpoint() { [[ " $MOUNTED " == *" $2 "* ]]; }
sudo() {
    printf 'CALL %s\n' "$*" >&2
    if [[ $1 == "$FAIL" ]]; then return 5; fi
    if [[ $1 == lvs ]]; then printf '  %s\n  \n' "$IN_USE"; fi
}
"""
        result = subprocess.run(
            [BASH, "-c", stub + example],
            input=answer,
            env={"FAIL": fail, "IN_USE": in_use, "MOUNTED": mounted},
            capture_output=True,
            text=True,
            timeout=5,
        )
        return result.returncode, re.findall(r"^CALL (.+)$", result.stderr, re.M)

    def test_unmounts_both_volumes_before_merging(self):
        code, calls = self.run_example()
        self.assertEqual(code, 0)
        self.assertEqual(
            calls,
            [
                "umount /mnt/snapshot",
                "umount /mnt/data",
                CHECK,
                f"lvconvert --merge {SNAP}",
                f"mount {LV} /mnt/data",
            ],
        )

    def test_does_not_merge_while_a_volume_is_open(self):
        # Another mount or process can keep a volume open after both umounts.
        code, calls = self.run_example(in_use="open", mounted="")
        self.assertEqual(code, 1)
        self.assertEqual(calls, [CHECK])

    def test_stops_at_each_failed_step(self):
        for step, count in (("umount", 1), ("lvs", 3), ("lvconvert", 4), ("mount", 5)):
            with self.subTest(step=step):
                code, calls = self.run_example(fail=step)
                self.assertEqual(code, 5)
                self.assertEqual(len(calls), count)
                self.assertEqual(calls[-1].split()[0], step)

    def test_requires_explicit_snapshot_before_unmount(self):
        for answer in ("", "y\n", LV + "\n"):
            with self.subTest(answer=answer):
                code, calls = self.run_example(answer=answer)
                self.assertNotEqual(code, 0)
                self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
