"""Regression tests for redis-admin auth/warning classification and IPv6 local hosts."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parents[1] / "devops" / "redis-admin"
SCRIPT = SKILL_DIR / "scripts" / "redis_persistence_dir.py"

PASSWORD_WARNING = (
    "Warning: Using a password with '-a' or '-u' option on the command line "
    "interface may not be safe."
)

STUB_TEMPLATE = """#!/usr/bin/env python3
import os
import sys

sys.stdout.write(os.environ.get("STUB_STDOUT", ""))
sys.stderr.write(os.environ.get("STUB_STDERR", ""))
sys.exit(int(os.environ.get("STUB_EXIT", "0")))
"""


class AuthAndIpv6LocalTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        stub = self.bin / "redis-cli"
        stub.write_text(STUB_TEMPLATE, encoding="utf-8")
        stub.chmod(0o755)
        self.env = os.environ.copy()
        self.env["PATH"] = str(self.bin) + os.pathsep + self.env.get("PATH", "")

    def run_script(self, *args, stdout="", stderr="", exit_code=0):
        env = dict(self.env)
        env["STUB_STDOUT"] = stdout
        env["STUB_STDERR"] = stderr
        env["STUB_EXIT"] = str(exit_code)
        return subprocess.run(
            [sys.executable, str(SCRIPT)] + list(args),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            env=env,
            cwd=str(SKILL_DIR),
        )

    def test_real_redis_cli_auth_failures_exit_auth(self):
        cases = (
            ("cliAuth warning on stderr", "", "Warning: AUTH failed\n", 1),
            (
                "redis-cli AUTH failed wrapper",
                "",
                "AUTH failed: WRONGPASS invalid username-password pair or user is disabled.\n",
                1,
            ),
            ("Redis 5 wrong password", "ERR invalid password\n\n", "", 0),
            (
                "Redis 6/7 AUTH without password",
                "ERR AUTH <password> called without any password configured for the default user. "
                "Are you sure your configuration is correct?\n",
                "",
                0,
            ),
            (
                "Redis 5 AUTH without password",
                "ERR Client sent AUTH, but no password is set\n",
                "",
                0,
            ),
        )
        for label, stdout, stderr, exit_code in cases:
            with self.subTest(case=label):
                result = self.run_script(
                    stdout=stdout, stderr=stderr, exit_code=exit_code
                )
                self.assertEqual(result.returncode, 3, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertIn("REDISCLI_AUTH", result.stderr)

    def test_redis7_acl_noperm_subcommand_format_exits_config(self):
        result = self.run_script(
            stdout="NOPERM for user 'default' on command 'config|get'\n\n"
        )
        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn("NOPERM", result.stderr)
        self.assertIn("INFO", result.stderr)

    def test_warning_prefixed_stdout_classifies_auth_and_config(self):
        cases = (
            ("NOAUTH Authentication required.", 3, "REDISCLI_AUTH"),
            (
                "WRONGPASS invalid username-password pair or user is disabled.",
                3,
                "REDISCLI_AUTH",
            ),
            (
                "NOPERM this user has no permissions to run the 'config' command",
                4,
                "INFO",
            ),
            ("ERR CONFIG GET disabled", 4, "INFO"),
        )
        for reply, expected_code, expected_text in cases:
            with self.subTest(reply=reply):
                result = self.run_script(
                    stdout="%s\n%s\n" % (PASSWORD_WARNING, reply)
                )
                self.assertEqual(result.returncode, expected_code, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertIn(expected_text, result.stderr)

    def test_warning_prefixed_stderr_classifies_auth_and_config(self):
        cases = (
            ("Warning: AUTH failed", 3, "REDISCLI_AUTH"),
            ("NOAUTH Authentication required.", 3, "REDISCLI_AUTH"),
            (
                "NOPERM this user has no permissions to run the 'config' command",
                4,
                "INFO",
            ),
        )
        for line, expected_code, expected_text in cases:
            with self.subTest(line=line):
                result = self.run_script(
                    "-e",
                    stdout="",
                    stderr="%s\n%s\n" % (PASSWORD_WARNING, line),
                    exit_code=1,
                )
                self.assertEqual(result.returncode, expected_code, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertIn(expected_text, result.stderr)

    def test_unclassified_stdout_falls_back_to_classified_stderr(self):
        cases = (
            ("NOAUTH Authentication required.\n", 3, "REDISCLI_AUTH"),
            ("Warning: AUTH failed\n", 3, "REDISCLI_AUTH"),
            (
                "AUTH failed: WRONGPASS invalid username-password pair or user is disabled.\n",
                3,
                "REDISCLI_AUTH",
            ),
            (
                "NOPERM this user has no permissions to run the 'config' command\n",
                4,
                "INFO",
            ),
            ("ERR CONFIG GET disabled\n", 4, "INFO"),
        )
        for stderr, expected_code, expected_text in cases:
            with self.subTest(stderr=stderr.strip()):
                result = self.run_script(
                    stdout=PASSWORD_WARNING + "\n",
                    stderr=stderr,
                    exit_code=1,
                )
                self.assertEqual(result.returncode, expected_code, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertIn(expected_text, result.stderr)

    def test_standalone_warning_without_auth_or_config_error_stays_cli_error(self):
        result = self.run_script(stdout=PASSWORD_WARNING + "\n")
        self.assertEqual(result.returncode, 5, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn("unexpected reply", result.stderr)

    def test_ipv6_unspecified_and_localhost_fqdn_hosts_are_local(self):
        hosts = (
            "::",
            "[::]",
            "0:0:0:0:0:0:0:0",
            "::ffff:0.0.0.0",
            "::ffff:0:0",
            "localhost.",
            "LOCALHOST.",
        )
        for host in hosts:
            with self.subTest(host=host):
                result = self.run_script(
                    "-h", host, stdout="dir\n/var/lib/redis\n"
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "/var/lib/redis\n")
                self.assertEqual(result.stderr, "")

    def test_ipv6_unspecified_and_localhost_fqdn_uris_are_local(self):
        uris = (
            "redis://[::]:6379/0",
            "redis://[0:0:0:0:0:0:0:0]:6379/0",
            "redis://[::ffff:0.0.0.0]:6379/0",
            "redis://localhost.:6379/0",
        )
        for uri in uris:
            with self.subTest(uri=uri):
                result = self.run_script(
                    "-u", uri, stdout="dir\n/var/lib/redis\n"
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "/var/lib/redis\n")
                self.assertEqual(result.stderr, "")

    def test_malformed_dots_and_remote_ipv6_remain_remote(self):
        cases = (
            ("-h", "."),
            ("-h", "localhost.."),
            ("-h", "127.0.0.1."),
            ("-h", "2001:db8::1"),
            ("-h", "::ffff:10.0.0.5"),
            ("-h", "localhost.example.com"),
            ("-u", "redis://[2001:db8::1]:6379/0"),
            ("-u", "redis://.:6379/0"),
            ("-u", "redis://localhost..:6379/0"),
        )
        for args in cases:
            with self.subTest(args=args):
                result = self.run_script(*args, stdout="dir\n/var/lib/redis\n")
                self.assertEqual(result.returncode, 6, result.stderr)
                self.assertEqual(result.stdout, "/var/lib/redis\n")
                self.assertIn("remote host", result.stderr)


if __name__ == "__main__":
    unittest.main()
