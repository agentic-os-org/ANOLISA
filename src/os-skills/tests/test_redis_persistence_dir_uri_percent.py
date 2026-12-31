"""Regression tests for percent-encoded passwords in redis-admin -u URIs."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parents[1] / "devops" / "redis-admin"
SCRIPT = SKILL_DIR / "scripts" / "redis_persistence_dir.py"

STUB = """#!/usr/bin/env python3
import os
import sys

with open(os.environ["STUB_ARGV_FILE"], "w", encoding="utf-8") as handle:
    handle.write("\\n".join(sys.argv[1:]))
sys.stdout.write("dir\\n/var/lib/redis\\n")
"""


class RedisUriPercentPasswordTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.argv_file = self.tmp / "argv.txt"
        stub = self.bin / "redis-cli"
        stub.write_text(STUB, encoding="utf-8")
        stub.chmod(0o755)
        self.env = os.environ.copy()
        self.env["PATH"] = str(self.bin) + os.pathsep + self.env.get("PATH", "")
        self.env["STUB_ARGV_FILE"] = str(self.argv_file)

    def run_script(self, *args):
        return subprocess.run(
            [sys.executable, str(SCRIPT)] + list(args),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            env=self.env,
            cwd=str(SKILL_DIR),
        )

    def test_percent_encoded_colon_password_is_rejected(self):
        cases = (
            "redis://user%3Asecret@localhost:6379/0",
            "redis://user%3asecret@localhost:6379/0",
            "redis://%3Asecret@localhost:6379/0",
            "redis://user%3A@localhost:6379/0",
            "redis://%3A@localhost:6379/0",
            "redis://user%3Asecret@10.0.0.5:6379/0",
        )
        for uri in cases:
            with self.subTest(uri=uri):
                result = self.run_script("-u", uri)
                self.assertEqual(result.returncode, 64, result.stderr)
                self.assertIn("REDISCLI_AUTH", result.stderr)
                self.assertNotIn("secret", result.stderr)
                self.assertFalse(self.argv_file.exists())

    def test_literal_empty_password_uri_is_still_allowed(self):
        result = self.run_script("-u", "redis://user:@localhost:6379/0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "/var/lib/redis\n")
        self.assertEqual(
            self.argv_file.read_text(encoding="utf-8").splitlines(),
            ["-u", "redis://user:@localhost:6379/0", "--raw", "CONFIG", "GET", "dir"],
        )

    def test_percent_encoded_colon_in_username_with_empty_password_is_allowed(self):
        result = self.run_script("-u", "redis://user%3Aname:@localhost:6379/0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "/var/lib/redis\n")

    def test_bare_userinfo_uri_is_rejected_as_password(self):
        for uri in (
            "redis://user@localhost:6379/0",
            "redis://user%2Fsecret@localhost:6379/0",
        ):
            with self.subTest(uri=uri):
                result = self.run_script("-u", uri)
                self.assertEqual(result.returncode, 64, result.stderr)
                self.assertIn("REDISCLI_AUTH", result.stderr)
                self.assertNotIn("secret", result.stderr)
                self.assertFalse(self.argv_file.exists())

    def test_empty_userinfo_uri_is_still_allowed(self):
        result = self.run_script("-u", "redis://@localhost:6379/0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "/var/lib/redis\n")

    def test_invalid_percent_encoding_is_rejected(self):
        for uri in (
            "redis://user%ZZ@localhost:6379/0",
            "redis://user% 1@localhost:6379/0",
            "redis://user%+1@localhost:6379/0",
            "redis://user%ZZ:@localhost:6379/0",
        ):
            with self.subTest(uri=uri):
                result = self.run_script("-u", uri)
                self.assertEqual(result.returncode, 64, result.stderr)
                self.assertIn("percent-encoding", result.stderr)
                self.assertFalse(self.argv_file.exists())


if __name__ == "__main__":
    unittest.main()
