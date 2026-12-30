# SPDX-License-Identifier: Apache-2.0
"""Run the ALinux ext4 shrink recipe without touching any devices."""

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


@unittest.skipUnless(BASH, "requires bash")
class LvmShrinkTests(unittest.TestCase):
    def run_example(
        self, *, answer=LV + "\n", fail="", mounted="252:0 ext4 /", targets="/mnt/data"
    ):
        section = GUIDE.read_text(encoding="utf-8").split("### 缩减 LVM 卷", 1)[1]
        example = re.search(r"```bash\n(.*?)```", section, re.S).group(1)
        stub = r"""
PATH=/no-external-commands
mountpoint() { echo '252:0'; }
findmnt() {
    case "$*" in
        *"-M /mnt/data") printf '%s\n' "$MOUNTED" ;;
        *"-S 252:0") printf '%s\n' "$TARGETS" ;;
        *) return 1 ;;
    esac
}
sudo() {
    printf 'CALL %s\n' "$*" >&2
    if [[ $1 == "$FAIL" ]]; then return 5; fi
}
"""
        result = subprocess.run(
            [BASH, "-c", stub + example],
            input=answer,
            env={"FAIL": fail, "MOUNTED": mounted, "TARGETS": targets},
            capture_output=True,
            text=True,
            timeout=5,
        )
        return result.returncode, re.findall(r"^CALL (.+)$", result.stderr, re.M)

    def test_stops_at_each_failed_step(self):
        steps = ["umount", "e2fsck", "lvreduce", "mount"]
        for index, step in enumerate(steps):
            with self.subTest(step=step):
                code, calls = self.run_example(fail=step)
                self.assertEqual(code, 5)
                self.assertEqual([c.split()[0] for c in calls], steps[: index + 1])

    def test_requires_explicit_volume_before_unmount(self):
        for answer in ("", "y\n", "/dev/vg_data/other\n"):
            with self.subTest(answer=answer):
                code, calls = self.run_example(answer=answer)
                self.assertNotEqual(code, 0)
                self.assertEqual(calls, [])

    def test_requires_one_matching_ext4_mount(self):
        for mapping in (
            {"mounted": "252:1 ext4 /"},
            {"mounted": "252:0 xfs /"},
            {"mounted": "252:0 ext4 /subdir"},
            {"mounted": "252:0 ext4 /\n0:28 tmpfs /"},
            {"targets": "/mnt/data\n/mnt/extra"},
        ):
            with self.subTest(mapping=mapping):
                code, calls = self.run_example(**mapping)
                self.assertNotEqual(code, 0)
                self.assertEqual(calls, [])

    def test_checks_and_shrinks_the_same_volume(self):
        code, calls = self.run_example()
        self.assertEqual(code, 0)
        self.assertEqual(
            calls,
            [
                "umount /mnt/data",
                f"e2fsck -fn {LV}",
                f"lvreduce --resizefs -L 8G {LV}",
                f"mount {LV} /mnt/data",
            ],
        )


if __name__ == "__main__":
    unittest.main()
