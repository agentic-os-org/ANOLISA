# SPDX-License-Identifier: Apache-2.0
"""Run the documented temporary file cleanup in a scratch directory."""

import os
import re
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

GUIDE = (
    Path(__file__).resolve().parents[1]
    / "system-admin/alinux-admin/references/filesystem-management.md"
)
RULES = """\
# /usr/lib/tmpfiles.d/tmp.conf
q /tmp 1777 root root 10d
q /var/tmp 1777 root root 30d
d /var/tmpfiles 0755 root root 1d
"""


@unittest.skipUnless(shutil.which("bash"), "requires bash")
class TmpCleanupDocsTests(unittest.TestCase):
    def test_recently_written_files_are_kept(self):
        section = GUIDE.read_text(encoding="utf-8").split("**临时文件:**", 1)[1]
        section = section.split("\n**", 1)[0]
        example = "\n".join(re.findall(r"```bash\n(.*?)```", section, re.S))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            active = []
            for name in ("tmp", "var/tmp"):
                directory = root / name
                directory.mkdir(parents=True)
                path = directory / "active.log"
                path.write_text("still being written\n")
                now = time.time()
                # Written now, last read 60 days ago.
                os.utime(path, (now - 60 * 86400, now))
                active.append(path)
            stub = r"""
sudo() { "$@"; }
systemctl() { :; }
systemd-tmpfiles() {
    if [[ $1 == --cat-config ]]; then printf '%s' "$RULES"; else printf 'CLEAN %s\n' "$*"; fi
}
"""
            script = re.sub(r"(?<=find )/(?=(?:var/)?tmp )", '"$ROOT"/', example)
            result = subprocess.run(
                ["bash", "-c", stub + script],
                env={"PATH": os.environ["PATH"], "ROOT": str(root), "RULES": RULES},
                capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            for path in active:
                with self.subTest(path=path.relative_to(root)):
                    self.assertTrue(path.exists())
                    self.assertNotIn(str(path), result.stdout)
        self.assertEqual(
            result.stdout.splitlines(),
            [
                "q /tmp 1777 root root 10d",
                "q /var/tmp 1777 root root 30d",
                "CLEAN --clean --prefix=/tmp --prefix=/var/tmp",
            ],
        )


if __name__ == "__main__":
    unittest.main()
