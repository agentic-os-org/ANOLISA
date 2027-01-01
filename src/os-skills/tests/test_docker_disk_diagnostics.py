#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Exercise the Docker disk check without privileges or a running daemon."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1] / "devops/docker-admin"
GUIDE = SKILL / "references/diagnostics-quickref.md"


def has_gnu_find() -> bool:
    if os.name != "posix" or not shutil.which("find"):
        return False
    result = subprocess.run(
        ["find", "--version"], capture_output=True, text=True, check=False, timeout=5
    )
    return "GNU findutils" in result.stdout


@unittest.skipUnless(shutil.which("bash") and has_gnu_find(), "needs Bash and GNU find")
class DockerDiskDiagnosticsTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        # Keep the real sudo and docker out of the command search path.
        for tool in ("find", "sort", "sed"):
            (self.work / tool).symlink_to(shutil.which(tool))
        self.data = self.work / "O'Brien data [01]"
        self.logs = self.data / "containers"
        self.logs.mkdir(parents=True)
        self.calls = self.work / "calls"
        guide = GUIDE.read_text(encoding="utf-8")
        section = guide.split("## Disk and log footprint\n", 1)[1].split("\n## ", 1)[0]
        self.block = section.split("```bash\n", 1)[1].split("```", 1)[0]
        # Record calls and allow find to visit only the fixture directory.
        stub = self.work / "sudo"
        stub.write_text(
            """#!/bin/sh
echo "$1" >> "$CALLS"
case "$1" in
    docker)
        [ "$2" = --host ] && [ "$3" = unix:///var/run/docker.sock ] && [ "$4" = info ] || exit 92
        printf '%s\\n' "$DATA"
        exit "$DOCKER_RC" ;;
    df) [ "$4" = "$FIXTURE" ] && exit "$DF_RC" ;;
    find) [ "$2" = "$FIXTURE/containers" ] && exec "$@" ;;
esac
exit 91
""",
            encoding="utf-8",
        )
        stub.chmod(0o755)

    def check(
        self, data: str | None = None, docker_rc: int = 0, df_rc: int = 0
    ) -> subprocess.CompletedProcess[str]:
        self.calls.write_text("", encoding="utf-8")
        return subprocess.run(
            [shutil.which("bash"), "-c", self.block],
            cwd=self.work,
            env={
                "PATH": str(self.work),
                "CALLS": str(self.calls),
                "FIXTURE": str(self.data),
                "DATA": str(self.data if data is None else data),
                "DOCKER_RC": str(docker_rc),
                "DF_RC": str(df_rc),
            },
            capture_output=True,
            check=False,
            text=True,
            timeout=10,
        )

    def test_lists_largest_ten_current_logs_under_literal_root(self) -> None:
        expected = []
        for i in range(1, 13):
            folder = self.logs / str(i)
            folder.mkdir()
            log = folder / f"{i}-json.log"
            log.write_bytes(b"x" * i)
            expected.append(f"{i}\t{log}")
            (folder / f"{i}-json.log.1").write_bytes(b"x" * 100)
        (self.logs / "parent-json.log").write_bytes(b"x" * 100)
        (self.logs / "1" / "link-json.log").symlink_to(self.logs / "parent-json.log")
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), expected[::-1][:10])

    def test_lookup_and_filesystem_failures_stop_before_scan(self) -> None:
        for data in ("", "/", "//", "relative", "/one\n/two", "/two\tlogs"):
            with self.subTest(data=data):
                self.assertNotEqual(self.check(data).returncode, 0)
                self.assertEqual(self.calls.read_text().splitlines(), ["docker"])
        self.assertNotEqual(self.check(docker_rc=1).returncode, 0)
        self.assertEqual(self.calls.read_text().splitlines(), ["docker"])
        self.assertNotEqual(self.check(df_rc=1).returncode, 0)
        self.assertEqual(self.calls.read_text().splitlines(), ["docker", "df"])

    def test_no_logs_is_distinct_from_failed_scan(self) -> None:
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.logs.rmdir()
        self.assertNotEqual(self.check().returncode, 0)


if __name__ == "__main__":
    unittest.main()
