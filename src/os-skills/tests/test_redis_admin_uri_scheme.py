"""Offline regression tests for case-insensitive Redis URI schemes."""

import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "devops/redis-admin/scripts/redis_persistence_dir.py"


def load_script():
    """Load the executable as a module without putting bytecode in the tree."""
    spec = importlib.util.spec_from_file_location("redis_persistence_dir", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


REDIS = load_script()

STUB = """#!/usr/bin/env python3
import os
import sys

path = os.environ.get("URI_ARGV_FILE")
if path:
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("\\n".join(sys.argv[1:]))
sys.stdout.write(os.environ.get("URI_STDOUT", "dir\\n/var/lib/redis\\n"))
sys.stderr.write(os.environ.get("URI_STDERR", ""))
sys.exit(int(os.environ.get("URI_EXIT", "0")))
"""


class UriParserTest(unittest.TestCase):
    """Exercise parser helpers directly so each URI boundary is explicit."""

    def test_scheme_normalization_accepts_any_ascii_case(self):
        cases = (
            ("redis://localhost:6379/0", "redis"),
            ("REDIS://localhost:6379/0", "redis"),
            ("ReDiS://localhost:6379/0", "redis"),
            ("rediss://localhost:6379/0", "rediss"),
            ("REDISS://localhost:6379/0", "rediss"),
        )
        for uri, expected in cases:
            with self.subTest(uri=uri):
                self.assertEqual(REDIS._uri_scheme(uri), expected)

    def test_scheme_parser_rejects_missing_separator(self):
        for uri in ("redis:/localhost", "redis", "://localhost", ""):
            with self.subTest(uri=uri):
                self.assertEqual(REDIS._uri_scheme(uri), "")
                self.assertIsNone(REDIS._supported_uri_scheme(uri))

    def test_split_uri_keeps_original_userinfo_and_authority(self):
        cases = (
            ("REDIS://alice@localhost:6379/0", ("alice", "localhost:6379")),
            ("rEdIsS://localhost:6379", ("", "localhost:6379")),
            ("REDIS://alice@localhost:6379/0?x=1", ("alice", "localhost:6379")),
        )
        for uri, expected in cases:
            with self.subTest(uri=uri):
                self.assertEqual(REDIS._split_uri(uri), expected)

    def test_uri_host_extracts_local_and_remote_hosts(self):
        cases = (
            ("REDIS://localhost:6379/0", (True, "localhost")),
            ("redISS://[::1]:6379/0", (True, "::1")),
            ("ReDiS://10.0.0.5:6379/0", (False, "10.0.0.5")),
            ("REDISS://cache.example:6379/0", (False, "cache.example")),
        )
        for uri, expected in cases:
            with self.subTest(uri=uri):
                self.assertEqual(REDIS._uri_host(uri), expected)


class UriCommandTest(unittest.TestCase):
    """Run the command with a local stub instead of contacting Redis."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        cli = self.bin / "redis-cli"
        cli.write_text(STUB, encoding="utf-8")
        cli.chmod(0o755)
        self.argv_file = self.root / "argv.txt"
        self.env = os.environ.copy()
        self.env["PATH"] = str(self.bin) + os.pathsep + self.env.get("PATH", "")
        self.env["URI_ARGV_FILE"] = str(self.argv_file)

    def run_script(self, *args, stdout="dir\n/var/lib/redis\n", exit_code=0):
        env = dict(self.env)
        env["URI_STDOUT"] = stdout
        env["URI_EXIT"] = str(exit_code)
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT), *args],
            cwd=str(SCRIPT.parent.parent),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
        )

    def test_lower_upper_and_mixed_schemes_reach_redis_cli(self):
        for scheme in ("redis", "REDIS", "ReDiS", "rediss", "REDISS", "rEdIsS"):
            with self.subTest(scheme=scheme):
                result = self.run_script("-u", scheme + "://localhost:6379/0")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "/var/lib/redis\n")
                self.assertEqual(result.stderr, "")

    def test_mixed_case_remote_uri_is_classified_as_remote(self):
        result = self.run_script("-u", "rEdIs://10.0.0.5:6379/0")
        self.assertEqual(result.returncode, 6, result.stderr)
        self.assertEqual(result.stdout, "/var/lib/redis\n")
        self.assertIn("remote host 10.0.0.5", result.stderr)

    def test_unsupported_scheme_is_rejected_before_cli_invocation(self):
        for uri in ("http://localhost:6379/0", "REDIS+UNIX:///tmp/redis.sock"):
            with self.subTest(uri=uri):
                result = self.run_script("-u", uri)
                self.assertEqual(result.returncode, 64, result.stderr)
                self.assertIn("unsupported URI scheme", result.stderr)
                self.assertFalse(self.argv_file.exists())

    def test_missing_scheme_separator_is_rejected_before_cli_invocation(self):
        result = self.run_script("-u", "REDIS:/localhost:6379/0")
        self.assertEqual(result.returncode, 64, result.stderr)
        self.assertIn("unsupported URI scheme", result.stderr)
        self.assertFalse(self.argv_file.exists())

    def test_other_connection_options_remain_forwarded(self):
        result = self.run_script(
            "-u",
            "REDIS://localhost:6379/0",
            "--tls",
            "--user",
            "reader",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.argv_file.read_text(encoding="utf-8").splitlines(),
            [
                "-u",
                "REDIS://localhost:6379/0",
                "--tls",
                "--user",
                "reader",
                "--raw",
                "CONFIG",
                "GET",
                "dir",
            ],
        )


if __name__ == "__main__":
    unittest.main()
