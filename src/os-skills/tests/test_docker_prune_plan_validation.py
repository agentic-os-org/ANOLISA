"""Exercise the docker prune plan CLI without a Docker daemon."""

import os
from pathlib import Path
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]
DOCKER = ROOT / "devops/docker-admin/scripts/docker_prune_plan.py"


class DockerPrunePlanCliTests(unittest.TestCase):
    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, str(DOCKER), *args],
            capture_output=True, text=True, timeout=30,
        )

    def test_reject_abbreviated_options(self):
        for option in ("--a", "--vol", "--build", "--unt=24h"):
            with self.subTest(option=option):
                result = self.run_cli(option)
                self.assertEqual(result.returncode, 2)
                self.assertIn("unrecognized arguments", result.stderr)
                self.assertEqual(result.stdout, "")

    def test_no_arguments_prints_plan(self):
        result = self.run_cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("docker system prune\n", result.stdout)

    @unittest.skipIf(os.name == "nt", "pipe semantics differ on Windows")
    def test_closed_stdout_exits_one_without_traceback(self):
        read_fd, write_fd = os.pipe()
        os.close(read_fd)
        try:
            result = subprocess.run(
                [sys.executable, str(DOCKER)],
                stdout=write_fd, stderr=subprocess.PIPE, timeout=30,
            )
        finally:
            os.close(write_fd)
        self.assertEqual(result.returncode, 1)
        self.assertIn(b"cannot write prune plan", result.stderr)
        self.assertNotIn(b"Traceback", result.stderr)
        self.assertNotIn(b"Exception ignored", result.stderr)


if __name__ == "__main__":
    unittest.main()
