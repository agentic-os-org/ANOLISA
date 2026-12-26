#!/usr/bin/env python3
"""Reject incomplete cached kernel sources and extract a clean copy."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "devops"
    / "kernel-dev"
    / "scripts"
    / "build-kernel.sh"
)


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "POSIX bash required")
class BuildKernelSourceCacheTest(unittest.TestCase):
    def _run_prepare(self, work: Path, logs: Path) -> subprocess.CompletedProcess[str]:
        harness = f"""
            set -euo pipefail
            source "{SCRIPT}"
            WORK_DIR="{work}"
            LOG_FILE="{logs}"
            wget() {{
                echo wget >> "{logs}"
                printf 'complete-archive' > linux-6.13.4.tar.xz
            }}
            tar() {{
                echo tar >> "{logs}"
                [ "$2" = "{work}/linux-6.13.4.tar.xz" ] || return 1
                grep -q complete "$2" || return 1
                mkdir -p linux-6.13.4
                printf 'VERSION = 6\\n' > linux-6.13.4/Makefile
                touch linux-6.13.4/extracted
            }}
            prepare_upstream_source "6.13.4" "https://cdn.kernel.org/example/linux-6.13.4.tar.xz"
        """
        return subprocess.run(
            ["/bin/bash", "-c", harness],
            text=True,
            capture_output=True,
            timeout=30,
            check=False,
        )

    def test_incomplete_source_directory_is_reextracted_from_cached_tarball(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work = root / "cache with spaces"
            work.mkdir()
            tarball = work / "linux-6.13.4.tar.xz"
            tarball.write_text("complete-archive", encoding="utf-8")
            source = work / "linux-6.13.4"
            source.mkdir()
            (source / "broken").write_text("partial", encoding="utf-8")
            logs = root / "calls.log"

            result = self._run_prepare(work, logs)

            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue((source / "Makefile").is_file())
            self.assertTrue((source / "extracted").is_file())
            self.assertFalse((source / "broken").exists())
            self.assertEqual(logs.read_text(encoding="utf-8").splitlines(), ["tar"])
            self.assertEqual(
                sorted(path.name for path in work.iterdir()),
                ["linux-6.13.4", "linux-6.13.4.tar.xz"],
            )

    def test_valid_cached_source_without_redownload_is_reused(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work = root / "work"
            work.mkdir()
            (work / "linux-6.13.4.tar.xz").write_text("complete-archive", encoding="utf-8")
            source = work / "linux-6.13.4"
            source.mkdir()
            (source / "Makefile").write_text("VERSION = 6\n", encoding="utf-8")
            (source / "cached").write_text("keep", encoding="utf-8")
            logs = root / "calls.log"

            result = self._run_prepare(work, logs)

            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue((source / "cached").is_file())
            self.assertFalse(logs.exists())

    def test_incomplete_directory_without_tarball_downloads_and_reextracts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work = root / "work"
            work.mkdir()
            source = work / "linux-6.13.4"
            source.mkdir()
            (source / "broken").write_text("partial", encoding="utf-8")
            logs = root / "calls.log"

            result = self._run_prepare(work, logs)

            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue((work / "linux-6.13.4.tar.xz").is_file())
            self.assertTrue((source / "Makefile").is_file())
            self.assertFalse((source / "broken").exists())
            self.assertEqual(logs.read_text(encoding="utf-8").splitlines(), ["wget", "tar"])


    @unittest.skipUnless(
        os.name == "posix" and hasattr(os, "geteuid") and os.geteuid() != 0,
        "requires non-root POSIX permissions",
    )
    def test_unreadable_cached_makefile_is_reextracted(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work = root / "work"
            work.mkdir()
            (work / "linux-6.13.4.tar.xz").write_text("complete-archive", encoding="utf-8")
            source = work / "linux-6.13.4"
            source.mkdir()
            makefile = source / "Makefile"
            makefile.write_text("VERSION = 6\n", encoding="utf-8")
            (source / "stale").write_text("old", encoding="utf-8")
            logs = root / "calls.log"
            makefile.chmod(0)
            try:
                result = self._run_prepare(work, logs)
            finally:
                if makefile.exists():
                    makefile.chmod(0o644)
                source.chmod(0o755)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue((source / "Makefile").is_file())
            self.assertTrue((source / "extracted").is_file())
            self.assertFalse((source / "stale").exists())
            self.assertEqual(logs.read_text(encoding="utf-8").splitlines(), ["tar"])


if __name__ == "__main__":
    unittest.main()
