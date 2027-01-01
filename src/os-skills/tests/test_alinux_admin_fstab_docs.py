# SPDX-License-Identifier: Apache-2.0
"""Exercise the fstab preview without touching a block device or the host table."""

import re
import shutil
import subprocess
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1] / "system-admin/alinux-admin"
UUID = "b13cf9b1-ed2d-4c66-a021-c8d3a4ee579a"
PROBES = """
sudo() {
    case "$*" in
        "blkid "*"-s TYPE "*) printf '%s\\n' "$FS_TYPE"; return "$TYPE_STATUS" ;;
        "blkid "*"-s UUID "*) printf '%s\\n' "$FS_UUID"; return "$UUID_STATUS" ;;
        *) return 99 ;;
    esac
}
"""


class FstabPreviewTests(unittest.TestCase):
    def test_validation_does_not_mount_every_entry(self) -> None:
        for guide in (
            SKILL / "SKILL.md",
            SKILL / "references/filesystem-management.md",
        ):
            with self.subTest(guide=guide.name):
                text = guide.read_text(encoding="utf-8")
                self.assertNotRegex(text, r"(?m)^\s*(?:sudo\s+)?mount\s+-a\b")
                self.assertIn("findmnt --verify", text)

    @unittest.skipUnless(shutil.which("bash"), "requires Bash")
    def test_only_a_successful_ext4_probe_can_print_an_entry(self) -> None:
        text = (SKILL / "SKILL.md").read_text(encoding="utf-8")
        blocks = re.findall(r"^```bash\n(.*?)^```", text, re.MULTILINE | re.DOTALL)
        (preview,) = (b for b in blocks if "blkid" in b and "UUID" in b)
        self.assertNotIn("/etc/fstab", preview)
        self.assertNotIn("mkfs", preview)
        for fs_type, uuid, type_rc, uuid_rc, ok in (
            ("ext4", UUID, 0, 0, True),
            ("ext4", UUID, 2, 0, False),
            ("ext4", UUID, 0, 2, False),
            ("ext4", "", 0, 0, False),
            ("ext4", "invalid", 0, 0, False),
            ("ext4", UUID + "\n" + UUID, 0, 0, False),
            ("ext3", UUID, 0, 0, False),
        ):
            with self.subTest(fs=fs_type, uuid=uuid, type_rc=type_rc, uuid_rc=uuid_rc):
                result = subprocess.run(
                    [shutil.which("bash"), "-uc", PROBES + preview],
                    env={
                        "PATH": "/nonexistent",
                        "FS_TYPE": fs_type,
                        "FS_UUID": uuid,
                        "TYPE_STATUS": str(type_rc),
                        "UUID_STATUS": str(uuid_rc),
                    },
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if ok:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(
                        result.stdout.split(),
                        ["UUID=" + UUID, "/mnt/data", "ext4", "defaults", "0", "2"],
                    )
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(result.stdout, "")
                    self.assertTrue(result.stderr)


if __name__ == "__main__":
    unittest.main()
