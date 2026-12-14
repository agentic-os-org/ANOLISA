"""Exercise the enforcer's initial patch queue with real Git applications."""

from __future__ import annotations

import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "build-enforcer.sh"


class EnforcerPatchPathsTests(unittest.TestCase):
    def test_initial_queue_preserves_patch_paths_and_order(self) -> None:
        shell = shutil.which("sh")
        self.assertIsNotNone(shell, "a POSIX shell is required")
        source = SCRIPT.read_text(encoding="utf-8")
        # Run the production declarations and initial branch without fetching
        # ActPlane or building Rust. Real patches enforce argument and ordering
        # semantics at the Git boundary.
        declarations = source.split('PATCH_0001_FILE=', 1)[1].split(
            'CARGO=${CARGO:-cargo}', 1
        )[0]
        declarations = 'PATCH_0001_FILE=' + declarations
        branch = source.split(
            'if [ "$ACTUAL_BPF_LIB_BLOB" = "$ACTPLANE_BASE_BPF_LIB_BLOB" ]; then', 1
        )[1].split('elif ', 1)[0]
        names = re.findall(r'PATCH_\d+_FILE="\$PATCH_DIR/([^"]+)"', declarations)
        self.assertEqual(len(names), 13)

        for directory in ("checkout", "checkout with spaces [cache]"):
            with self.subTest(directory=directory), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / directory
                patches = root / "patches"
                repo = root / "actplane"
                patches.mkdir(parents=True)
                repo.mkdir()
                subprocess.run(["git", "init", "-q", str(repo)], check=True)
                target = repo / "payload"
                target.write_text("0\n", encoding="ascii")
                for index, name in enumerate(names, 1):
                    (patches / name).write_text(
                        "diff --git a/payload b/payload\n"
                        "--- a/payload\n+++ b/payload\n@@ -1 +1 @@\n"
                        f"-{index - 1}\n+{index}\n",
                        encoding="ascii",
                    )
                program = (
                    "set -eu\n"
                    f"PATCH_DIR={shlex.quote(patches.as_posix())}\n"
                    f"SOURCE_DIR={shlex.quote(repo.as_posix())}\n"
                    + declarations
                    + branch
                )
                result = subprocess.run(
                    [os.fspath(shell), "-s"],
                    input=program,
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(target.read_text(encoding="ascii"), "13\n")


if __name__ == "__main__":
    unittest.main()
