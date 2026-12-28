#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Exercise the bounded inventory commands printed by the Docker prune planner."""

import runpy
import subprocess
import tempfile
import unittest
from pathlib import Path


SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "devops"
    / "docker-admin"
    / "scripts"
    / "docker_prune_plan.py"
)


def run_listing(
    query: str, rows: str = "", status: int = 0
) -> subprocess.CompletedProcess:
    inventory = runpy.run_path(str(SCRIPT))["build_plan"]()["inventory"]
    command = next(line for line in inventory if query in line)
    with tempfile.TemporaryDirectory() as directory:
        docker = Path(directory) / "docker"
        docker.write_text(
            "#!/bin/sh\n"
            'if [ "$FAKE_STATUS" -ne 0 ]; then\n'
            '  echo "listing failed" >&2\n'
            '  exit "$FAKE_STATUS"\n'
            "fi\n"
            "exec cat\n",
            encoding="utf-8",
        )
        docker.chmod(0o700)
        return subprocess.run(
            ["/bin/sh", "-ec", command + "\necho finished"],
            cwd=directory,
            env={"PATH": directory + ":/usr/bin:/bin", "FAKE_STATUS": str(status)},
            input=rows,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            timeout=10,
        )


class BoundedInventoryTests(unittest.TestCase):
    def assert_listing_failure(self, query: str) -> None:
        result = run_listing(query, status=7)
        self.assertEqual(result.returncode, 7, query)
        self.assertEqual(result.stderr, "listing failed\n")
        self.assertEqual(result.stdout, "")

    def test_failed_disk_listing_stops_inventory(self) -> None:
        self.assert_listing_failure("docker system df -v")

    def test_failed_image_listing_stops_inventory(self) -> None:
        self.assert_listing_failure("docker image ls")

    def test_empty_listing_still_succeeds(self) -> None:
        for query in ("docker system df -v", "docker image ls"):
            with self.subTest(query=query):
                result = run_listing(query)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "finished\n")

    def test_large_listing_succeeds_and_keeps_display_limit(self) -> None:
        # Exceed the pipe buffer so an early reader exit can trigger SIGPIPE.
        rows = [f"row {index}\n" for index in range(80)]
        listing = "".join(rows) + "extra row\n" * 120000
        for query, limit in (("docker system df -v", 80), ("docker image ls", 50)):
            with self.subTest(query=query):
                result = run_listing(query, rows=listing)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "".join(rows[:limit]) + "finished\n")


if __name__ == "__main__":
    unittest.main()
