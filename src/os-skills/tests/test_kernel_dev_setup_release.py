"""setup.sh must reject an unusable uname -r before package or path use."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "devops"
    / "kernel-dev"
    / "scripts"
    / "setup.sh"
)


class SetupReleaseTest(unittest.TestCase):
    def run_with_release(self, release):
        with tempfile.TemporaryDirectory() as tmp:
            bindir = Path(tmp) / "bin"
            bindir.mkdir()
            uname = bindir / "uname"
            uname.write_text(
                "#!/bin/sh\n"
                'if [ "$1" = "-m" ]; then echo x86_64; '
                'elif [ "$1" = "-r" ]; then printf "%s\\n" "$FAKE_RELEASE"; '
                "else echo unknown; fi\n",
                encoding="utf-8",
            )
            uname.chmod(0o755)
            env = os.environ.copy()
            env["PATH"] = str(bindir) + os.pathsep + env.get("PATH", "")
            env["FAKE_RELEASE"] = release
            return subprocess.run(
                ["bash", str(SCRIPT)],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=10,
            )

    def test_rejects_path_like_and_empty_releases(self):
        for release in ("../escape", "a/b", "", ".", "..", "-bad", "has space"):
            with self.subTest(release=release):
                result = self.run_with_release(release)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("invalid running kernel version", result.stderr)
                self.assertNotIn("Step 1: System Detection", result.stdout)
                self.assertNotIn("kernel-devel-", result.stdout)

    def test_accepts_ordinary_release_and_continues(self):
        result = self.run_with_release("6.6.102-5.alnx4.x86_64")
        self.assertIn("Kernel:       6.6.102-5.alnx4.x86_64", result.stdout)
        self.assertNotIn("invalid running kernel version", result.stderr)

    def test_strips_carriage_return_from_release(self):
        result = self.run_with_release("6.6.0\r")
        self.assertIn("Kernel:       6.6.0", result.stdout)
        self.assertNotIn("invalid running kernel version", result.stderr)

    def test_rejects_release_with_slash_before_build_path(self):
        result = self.run_with_release("6.6.0/../../tmp")
        self.assertEqual(result.returncode, 1)
        self.assertIn("invalid running kernel version", result.stderr)
        self.assertNotIn("/lib/modules/", result.stdout)
        self.assertNotIn("Step 2: OS Verification", result.stdout)

    def test_accepts_plus_and_underscore_in_release(self):
        for release in ("6.6.0+", "6.6.0_debug", "6.6.0-rc1"):
            with self.subTest(release=release):
                result = self.run_with_release(release)
                self.assertIn("Kernel:       %s" % release, result.stdout)
                self.assertNotIn("invalid running kernel version", result.stderr)

    def test_rejection_names_the_bad_release(self):
        result = self.run_with_release("../escape")
        self.assertIn("'../escape'", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_rejects_other_unsafe_release_characters(self):
        for release in ("6.6.0@host", "6.6.0:1", "6.6.0\nextra", "6.6.0\\tmp"):
            with self.subTest(release=repr(release)):
                result = self.run_with_release(release)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("invalid running kernel version", result.stderr)
                self.assertNotIn("Step 1: System Detection", result.stdout)

    def test_valid_release_reaches_architecture_check(self):
        result = self.run_with_release("6.6.102-5.alnx4.x86_64")
        self.assertIn("x86_64 architecture supported", result.stdout)
        self.assertNotIn("invalid running kernel version", result.stderr)

    def test_rejects_release_that_is_only_a_dot_or_dash_prefix(self):
        for release in (".", "..", "-6.6.0", ""):
            with self.subTest(release=repr(release)):
                result = self.run_with_release(release)
                self.assertEqual(result.returncode, 1)
                self.assertIn("invalid running kernel version", result.stderr)
                self.assertNotIn("Kernel Development Environment Setup", result.stdout)

    def test_invalid_release_does_not_print_the_setup_banner(self):
        result = self.run_with_release("../escape")
        self.assertNotIn("Kernel Development Environment Setup", result.stdout)
        self.assertNotIn("Architecture:", result.stdout)

    def test_rejects_release_with_whitespace_inside(self):
        for release in ("6.6.0 rc1", "6.6.0\trc1"):
            with self.subTest(release=repr(release)):
                result = self.run_with_release(release)
                self.assertEqual(result.returncode, 1)
                self.assertIn("invalid running kernel version", result.stderr)
                self.assertNotIn("Step 4: Installing Dependencies", result.stdout)

    def test_plus_release_still_prints_the_detected_kernel(self):
        result = self.run_with_release("6.6.0+")
        self.assertIn("Kernel:       6.6.0+", result.stdout)
        self.assertIn("Architecture: x86_64", result.stdout)


if __name__ == "__main__":
    unittest.main()
