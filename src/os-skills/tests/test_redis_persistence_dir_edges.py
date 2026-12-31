"""Check which host survives a Redis URI with no host/port field."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parents[1] / "devops" / "redis-admin"
SCRIPT = SKILL_DIR / "scripts" / "redis_persistence_dir.py"

CLI_STUB = """#!/usr/bin/env python3
import json
import sys
from pathlib import Path

Path("argv.json").write_text(json.dumps(sys.argv[1:]), encoding="utf-8")
print("dir")
print("/srv/redis")
"""


class InheritedHostTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.bin = Path(temp.name)
        (self.bin / "python3").symlink_to(sys.executable)
        cli = self.bin / "redis-cli"
        cli.write_text(CLI_STUB, encoding="utf-8")
        cli.chmod(0o755)

    def assert_remote(self, host: str, *args: str) -> None:
        result = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), *args],
            cwd=self.bin,
            env={"PATH": str(self.bin), "PYTHONDONTWRITEBYTECODE": "1"},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.assertEqual(result.returncode, 6, result.stderr)
        self.assertEqual(result.stdout, b"/srv/redis\n")
        self.assertIn(f"remote host {host};".encode(), result.stderr)
        self.assertIn(b"df -h", result.stderr)
        # Target inference must leave connection options and their order intact.
        forwarded = (self.bin / "argv.json").read_text(encoding="utf-8")
        self.assertEqual(
            json.loads(forwarded), [*args, "--raw", "CONFIG", "GET", "dir"]
        )

    def test_database_path_keeps_the_direct_host(self) -> None:
        self.assert_remote("cache.example", "-h", "cache.example", "-u", "redis:///2")

    def test_empty_uri_tail_and_root_path_keep_the_host(self) -> None:
        for uri in ("redis://", "redis:///"):
            with self.subTest(uri=uri):
                self.assert_remote("192.0.2.7", "-h", "192.0.2.7", "-u", uri)

    def test_tls_and_database_selection_preserve_host_spelling(self) -> None:
        self.assert_remote(
            "Cache.Example.",
            "-h",
            "Cache.Example.",
            "-p",
            "6380",
            "-u",
            "ReDiSs:///0",
            "--sni",
            "tls.example",
        )

    def test_empty_userinfo_does_not_supply_a_host(self) -> None:
        self.assert_remote("db.example", "-h", "db.example", "-u", "redis://@/1")

    def test_userinfo_without_a_database_path(self) -> None:
        self.assert_remote(
            "db.example", "-h", "db.example", "-u", "redis://reader:@"
        )

    def test_escaped_delimiters_stay_in_the_username(self) -> None:
        for name in ("team%40cache", "team%3Aops", "team%2Fread"):
            with self.subTest(name=name):
                self.assert_remote(
                    "db.example",
                    "-h",
                    "db.example",
                    "-u",
                    f"redis://{name}:@/2",
                )

    def test_previous_uri_contributes_only_its_host(self) -> None:
        self.assert_remote(
            "cache.example",
            "-u",
            "redis://reader:@cache.example:6380/1",
            "-u",
            "redis:///3",
        )

    def test_bracketed_ipv6_loses_brackets_and_port_only(self) -> None:
        self.assert_remote(
            "2001:db8::42",
            "-6",
            "-u",
            "rediss://[2001:db8::42]:6380/0",
            "-u",
            "rediss:///1",
        )

    def test_direct_ipv6_is_not_reparsed_as_an_authority(self) -> None:
        self.assert_remote(
            "::ffff:192.0.2.4", "-h", "::ffff:192.0.2.4", "-u", "redis:///0"
        )

    def test_last_explicit_uri_replaces_an_earlier_host(self) -> None:
        self.assert_remote(
            "second.example",
            "-h",
            "first.example",
            "-u",
            "redis://second.example:6379",
            "-u",
            "redis:///4",
        )

    def test_direct_host_replaces_an_earlier_uri(self) -> None:
        self.assert_remote(
            "second.example",
            "-u",
            "redis://first.example/0",
            "-h",
            "second.example",
            "-u",
            "redis://reader:@/1",
        )

    def test_multiple_partial_uris_do_not_reset_the_target(self) -> None:
        self.assert_remote(
            "db.example",
            "-h",
            "db.example",
            "-u",
            "redis:///1",
            "-n",
            "3",
            "-u",
            "redis://",
            "-u",
            "redis:///0",
        )

    def test_option_values_do_not_act_as_target_switches(self) -> None:
        for name in ("-s", "-u", "-h"):
            with self.subTest(name=name):
                self.assert_remote(
                    "cache.example",
                    "-h",
                    "cache.example",
                    "--name",
                    name,
                    "-u",
                    "redis:///2",
                )

    def test_other_option_values_do_not_act_as_target_switches(self) -> None:
        for option in ("--user", "--sni", "-p", "--tls-expected-peer-name"):
            with self.subTest(option=option):
                self.assert_remote(
                    "cache.example",
                    "-h",
                    "cache.example",
                    option,
                    "-s",
                    "-u",
                    "redis:///2",
                )

    def test_last_direct_host_replaces_a_previous_local_name(self) -> None:
        self.assert_remote(
            "second.example",
            "-h",
            "localhost",
            "-h",
            "second.example",
            "-u",
            "redis:///0",
        )

if __name__ == "__main__":
    unittest.main()
