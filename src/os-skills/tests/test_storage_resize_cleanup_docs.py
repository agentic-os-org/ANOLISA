# SPDX-License-Identifier: Apache-2.0
"""Run the documented cleanup before a resize with every command stubbed."""

import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

GUIDE = Path(__file__).resolve().parents[1] / "system-admin/storage-resize/reference.md"
STUB = """
for name in yum rpm uname systemd-tmpfiles package-cleanup rm; do
    eval "$name() { echo $name \\"\\$@\\"; }"
done
dnf() {
    if [[ "$*" == "repoquery -q --installonly --latest-limit=-2" ]]; then
        echo kernel-core-old
    else
        echo dnf "$@"
    fi
}
"""


@unittest.skipUnless(shutil.which("bash"), "requires bash")
class StorageResizeCleanupDocsTests(unittest.TestCase):
    def test_cleanup_keeps_files_in_use(self):
        section = GUIDE.read_text(encoding="utf-8").split("### 1. 扩容前清理空间\n", 1)[1]
        section = section.split("\n### ", 1)[0]
        example = "\n".join(re.findall(r"```bash\n(.*?)```", section, re.S))
        with tempfile.TemporaryDirectory() as empty:
            # No real command can run: PATH has no programs.
            result = subprocess.run(
                [shutil.which("bash"), "-ec", STUB + example],
                env={"PATH": empty}, cwd=empty, capture_output=True, text=True, timeout=10,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout.splitlines(),
            [
                "yum clean all",
                "systemd-tmpfiles --clean --prefix=/tmp --prefix=/var/tmp",
                "uname -r",
                "rpm -q kernel-core",
                "kernel-core-old",
                "dnf remove kernel-core-old",
            ],
        )


if __name__ == "__main__":
    unittest.main()
