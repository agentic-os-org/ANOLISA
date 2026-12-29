"""Regression tests for the redis-admin persistence-dir check."""

import ast
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parents[1] / "devops" / "redis-admin"
SCRIPT = SKILL_DIR / "scripts" / "redis_persistence_dir.py"
SKILL = SKILL_DIR / "SKILL.md"
QUICKREF = SKILL_DIR / "references" / "diagnostics-quickref.md"
CHECKLIST = SKILL_DIR / "references" / "persistence-safety-checklist.md"

STUB_TEMPLATE = """#!/usr/bin/env python3
import os
import sys

argv_file = os.environ.get("STUB_ARGV_FILE")
if argv_file:
    with open(argv_file, "w", encoding="utf-8") as handle:
        handle.write("\\n".join(sys.argv[1:]))
sys.stdout.write(os.environ.get("STUB_STDOUT", ""))
sys.stderr.write(os.environ.get("STUB_STDERR", ""))
sys.exit(int(os.environ.get("STUB_EXIT", "0")))
"""

DF_TEMPLATE = """#!/usr/bin/env python3
import os
import sys

with open(os.environ["STUB_DF_LOG"], "a", encoding="utf-8") as handle:
    handle.write(" ".join(sys.argv[1:]) + "\\n")
print("Filesystem 1K-blocks Used Available Use% Mounted on")
"""


def _documented_block():
    text = SKILL.read_text(encoding="utf-8")
    blocks = re.findall(r"^```bash\n(.*?)^```$", text, re.M | re.S)
    matches = [
        block
        for block in blocks
        if "CONFIG GET dir" in block
        and ("redis_persistence_dir.py" in block or "tail -1" in block)
    ]
    if len(matches) != 1:
        raise AssertionError(
            "expected one persistence-dir bash block, got %d" % len(matches)
        )
    return matches[0]


class PersistenceDirTestBase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.argv_file = self.tmp / "argv.txt"
        self.df_log = self.tmp / "df.txt"
        stub = self.bin / "redis-cli"
        stub.write_text(STUB_TEMPLATE, encoding="utf-8")
        stub.chmod(0o755)
        df = self.bin / "df"
        df.write_text(DF_TEMPLATE, encoding="utf-8")
        df.chmod(0o755)
        python3 = self.bin / "python3"
        if not python3.exists():
            python3.symlink_to(sys.executable)
        self.env = os.environ.copy()
        self.env["PATH"] = str(self.bin) + os.pathsep + self.env.get("PATH", "")
        self.env["STUB_ARGV_FILE"] = str(self.argv_file)
        self.env["STUB_DF_LOG"] = str(self.df_log)

    def stub_env(self, stdout="", stderr="", exit_code=0):
        env = dict(self.env)
        env["STUB_STDOUT"] = stdout
        env["STUB_STDERR"] = stderr
        env["STUB_EXIT"] = str(exit_code)
        return env

    def run_script(self, *args, **kwargs):
        env = kwargs.pop("env", None)
        if env is None:
            env = self.stub_env(
                kwargs.pop("stdout", ""),
                kwargs.pop("stderr", ""),
                kwargs.pop("exit_code", 0),
            )
        return subprocess.run(
            [sys.executable, str(SCRIPT)] + list(args),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            env=env,
            cwd=str(SKILL_DIR),
        )

    def run_block(self, stdout="", stderr="", exit_code=0):
        block = _documented_block().replace("<skill-dir>", str(SKILL_DIR))
        script = self.tmp / "documented.sh"
        script.write_text(block, encoding="utf-8")
        return subprocess.run(
            ["bash", str(script)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            env=self.stub_env(stdout, stderr, exit_code),
            cwd=str(SKILL_DIR),
        )

    def df_calls(self):
        if not self.df_log.exists():
            return []
        return self.df_log.read_text(encoding="utf-8").splitlines()


class ScriptTest(PersistenceDirTestBase):
    def test_stderr_errors_override_a_path_even_on_exit_zero(self) -> None:
        for diagnostic, code, hint in (
            ("Warning: AUTH failed", 3, "REDISCLI_AUTH"),
            ("NOPERM CONFIG denied", 4, "INFO"),
        ):
            for args in ((), ("-h", "db.example")):
                with self.subTest(diagnostic=diagnostic, args=args):
                    result = self.run_script(
                        *args,
                        stdout="dir\n/var/lib/redis\n",
                        stderr=f"Warning: client notice\n{diagnostic}\n",
                        exit_code=0,
                    )
                    self.assertEqual(result.returncode, code, result.stderr)
                    self.assertEqual(result.stdout, "")
                    self.assertIn(hint, result.stderr)

    def test_warning_preserves_a_path_containing_error_text(self) -> None:
        result = self.run_script(
            "--for-df",
            stdout="dir\n/data/sent auth\n",
            stderr="Warning: client notice\n",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "/data/sent auth\n")

    def test_failed_client_cannot_supply_a_directory(self) -> None:
        for stderr, code, message in (
            ("", 5, "status 1"),
            ("NOAUTH Authentication required.", 3, "REDISCLI_AUTH"),
            ("NOPERM CONFIG denied", 4, "INFO"),
        ):
            with self.subTest(stderr=stderr):
                result = self.run_script(
                    "-h",
                    "db.example",
                    stdout="dir\n/data\n",
                    stderr=stderr,
                    exit_code=1,
                )
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertIn(message, result.stderr)

    def test_resp3_map_preserves_directory_bytes(self):
        for options in (("-3",), ("--for-df", "-3", "-h", "localhost")):
            with self.subTest(options=options):
                result = self.run_script(*options, stdout="dir /data/cache files  \n")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "/data/cache files  \n")
                self.assertIn("-3", self.argv_file.read_text().splitlines())

    def test_resp3_map_still_checks_target_and_errors(self):
        for reply, options, error, status, expected in (
            ("dir /data\n", ("-h", "db.example"), "", 0, 6),
            ("dir relative\n", (), "", 0, 2),
            ("dir /data\n", (), "NOAUTH Authentication required.\n", 0, 3),
            ("dir /data\n", (), "", 1, 5),
            ("dir /data\nextra\n", (), "", 0, 5),
            ("dir /data", (), "", 0, 5),
            ("dir  /data\n", (), "", 0, 2),
            ("dirname /data\n", (), "", 0, 5),
        ):
            with self.subTest(reply=reply, options=options, error=error, status=status):
                result = self.run_script(
                    "--for-df", "-3", *options, stdout=reply, stderr=error, exit_code=status
                )
                self.assertEqual(result.returncode, expected, result.stderr)
                self.assertEqual(result.stdout, "/data\n" if expected == 6 else "")

    def test_resp2_does_not_accept_inline_values(self):
        for options in ((), ("-2",), ("--name", "-3")):
            with self.subTest(options=options):
                result = self.run_script("--for-df", *options, stdout="dir /data\n")
                self.assertEqual(result.returncode, 5, result.stderr)
                self.assertEqual(result.stdout, "")

    def test_absolute_dir_prints_path_and_exits_zero(self):
        result = self.run_script(stdout="dir\n/var/lib/redis\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "/var/lib/redis\n")
        self.assertEqual(result.stderr, "")

    def test_dir_with_spaces_is_preserved(self):
        result = self.run_script(stdout="dir\n/var/lib/redis data\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "/var/lib/redis data\n")

    def test_crlf_reply_is_normalized(self):
        result = self.run_script(stdout="dir\r\n/var/lib/redis\r\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "/var/lib/redis\n")

    def test_trailing_blank_line_is_ignored(self):
        result = self.run_script(stdout="dir\n/var/lib/redis\n\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "/var/lib/redis\n")

    def test_crlf_and_trailing_blank_rows_are_accepted(self):
        result = self.run_script(stdout="dir\r\n/var/lib/redis\r\n\r\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "/var/lib/redis\n")
        self.assertEqual(result.stderr, "")

    def test_extra_reply_rows_are_rejected(self):
        for stdout in (
            "dir\n/data\ndbfilename\ndump.rdb\n",
            "dir\r\n/data\r\nextra\r\n",
            "dir\n/data\n\nmore\n",
        ):
            with self.subTest(stdout=stdout):
                result = self.run_script(stdout=stdout)
                self.assertEqual(result.returncode, 5, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertIn("unexpected reply", result.stderr)

    def test_unicode_line_separators_in_dir_are_preserved(self):
        for separator in ("\u2028", "\u2029", "\u0085"):
            with self.subTest(separator=separator):
                expected = "/data/" + separator + "archive"
                result = self.run_script(stdout="dir\n" + expected + "\n")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, expected + "\n")
                self.assertEqual(result.stderr, "")

    def test_relative_dir_reports_server_working_directory(self):
        result = self.run_script(stdout="dir\n./\n")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn("relative", result.stderr)
        self.assertIn("server", result.stderr)

    def test_noauth_reports_authentication(self):
        result = self.run_script(stdout="NOAUTH Authentication required.\n\n")
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn("REDISCLI_AUTH", result.stderr)
        self.assertNotIn("CONFIG unavailable", result.stderr)

    def test_wrongpass_reports_authentication(self):
        result = self.run_script(
            stdout="WRONGPASS invalid username-password pair or user is disabled.\n\n"
        )
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn("REDISCLI_AUTH", result.stderr)

    def test_noperm_reports_config_denied(self):
        result = self.run_script(
            stdout="NOPERM this user has no permissions to run the 'config' command\n\n"
        )
        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertIn("NOPERM", result.stderr)
        self.assertIn("INFO", result.stderr)

    def test_unknown_config_reports_unavailable(self):
        result = self.run_script(
            stdout="ERR unknown command 'CONFIG', with args beginning with: 'GET', 'dir'\n\n"
        )
        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertIn("INFO", result.stderr)

    def test_connection_failure_reports_stderr(self):
        result = self.run_script(
            stdout="",
            stderr="Could not connect to Redis at 127.0.0.1:6379: Connection refused\n",
            exit_code=1,
        )
        self.assertEqual(result.returncode, 5, result.stderr)
        self.assertIn("Connection refused", result.stderr)

    def test_missing_redis_cli_reports_not_found(self):
        empty_bin = self.tmp / "empty-bin"
        empty_bin.mkdir()
        python3 = empty_bin / "python3"
        python3.symlink_to(sys.executable)
        env = dict(self.env)
        env["PATH"] = str(empty_bin)
        result = self.run_script(env=env)
        self.assertEqual(result.returncode, 5, result.stderr)
        self.assertIn("redis-cli not found", result.stderr)

    def test_password_flag_is_rejected_before_running_redis_cli(self):
        result = self.run_script("-a", "secret", stdout="dir\n/var/lib/redis\n")
        self.assertEqual(result.returncode, 64, result.stderr)
        self.assertIn("REDISCLI_AUTH", result.stderr)
        self.assertFalse(self.argv_file.exists())

    def test_askpass_is_rejected(self):
        result = self.run_script("--askpass", stdout="dir\n/var/lib/redis\n")
        self.assertEqual(result.returncode, 64, result.stderr)
        self.assertFalse(self.argv_file.exists())

    def test_unsafe_arguments_are_rejected_before_running_redis_cli(self):
        cases = (
            ("-p", "6380", "EVAL", "redis.call('SET','pwn','1')", "0"),
            ("--eval", "script.lua"), ("--rdb", "/tmp/out.rdb"), ("-x",),
            ("--pipe",), ("--file", "commands.txt"), ("--",), ("--scan",),
            ("--bigkeys",), ("--monitor",), ("--bogus",),
        )
        for args in cases:
            with self.subTest(args=args):
                result = self.run_script(*args, stdout="dir\n/var/lib/redis\n")
                self.assertEqual(result.returncode, 64, result.stderr)
                self.assertFalse(self.argv_file.exists())

    def test_uri_password_and_spoofed_loopback_are_rejected(self):
        result = self.run_script("-u", "redis://:secret@localhost:6379/0", stdout="dir\n/var/lib/redis\n")
        self.assertEqual(result.returncode, 64, result.stderr)
        self.assertIn("REDISCLI_AUTH", result.stderr)
        self.assertFalse(self.argv_file.exists())
        remote = self.run_script("-h", "127.evil.com", stdout="dir\n/var/lib/redis\n")
        self.assertEqual(remote.returncode, 6, remote.stderr)
        self.assertIn("remote host 127.evil.com", remote.stderr)

    def test_attached_password_flags_are_rejected_without_echoing_values(self):
        for args in (("-a=secret",), ("-asecret",), ("--askpass=secret",), ("--pass=secret",)):
            with self.subTest(args=args):
                result = self.run_script(*args, stdout="dir\n/var/lib/redis\n")
                self.assertEqual(result.returncode, 64, result.stderr)
                self.assertIn("REDISCLI_AUTH", result.stderr)
                self.assertNotIn("secret", result.stderr)
                self.assertFalse(self.argv_file.exists())

    def test_unsupported_uri_scheme_does_not_echo_credentials(self):
        result = self.run_script(
            "-u", "ftp://user:secret@localhost:6379/0", stdout="dir\n/var/lib/redis\n"
        )
        self.assertEqual(result.returncode, 64, result.stderr)
        self.assertIn("unsupported URI scheme", result.stderr)
        self.assertNotIn("secret", result.stderr)
        self.assertNotIn("ftp://", result.stderr)
        self.assertFalse(self.argv_file.exists())

    def test_uri_password_with_slash_is_rejected(self):
        result = self.run_script(
            "-u", "redis://user:pa/ss@127.0.0.1:1", stdout="dir\n/var/lib/redis\n"
        )
        self.assertEqual(result.returncode, 64, result.stderr)
        self.assertIn("REDISCLI_AUTH", result.stderr)
        self.assertNotIn("pa/ss", result.stderr)
        self.assertFalse(self.argv_file.exists())

    def test_uri_with_multiple_at_signs_keeps_the_first_host(self):
        result = self.run_script(
            "-u", "redis://user:@10.0.0.5/0@localhost", stdout="dir\n/var/lib/redis\n"
        )
        self.assertEqual(result.returncode, 6, result.stderr)
        self.assertIn("remote host 10.0.0.5", result.stderr)

    def test_ipv4_mapped_ipv6_loopback_is_local(self):
        for args in (
            ("-h", "::ffff:127.0.0.1"),
            ("-u", "redis://[::ffff:127.0.0.1]:6379/0"),
        ):
            with self.subTest(args=args):
                result = self.run_script(*args, stdout="dir\n/var/lib/redis\n")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, "")

    def test_connection_args_are_forwarded(self):
        result = self.run_script("-p", "6380", stdout="dir\n/var/lib/redis\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.argv_file.read_text(encoding="utf-8").splitlines(),
            ["-p", "6380", "--raw", "CONFIG", "GET", "dir"],
        )

    def test_remote_host_warns_and_prints_dir(self):
        result = self.run_script("-h", "10.0.0.5", stdout="dir\n/var/lib/redis\n")
        self.assertEqual(result.returncode, 6, result.stderr)
        self.assertEqual(result.stdout, "/var/lib/redis\n")
        self.assertIn("remote host 10.0.0.5", result.stderr)
        self.assertIn("df -h", result.stderr)

    def test_local_hosts_are_not_remote(self):
        for host in ("localhost", "127.0.0.1", "127.0.0.2", "::1", "0.0.0.0"):
            with self.subTest(host=host):
                result = self.run_script(
                    "-h", host, stdout="dir\n/var/lib/redis\n"
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, "")

    def test_unix_socket_is_local(self):
        result = self.run_script(
            "-s", "/run/redis/redis.sock", stdout="dir\n/var/lib/redis\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")

    def test_uri_host_detection(self):
        remote = self.run_script(
            "-u", "redis://10.0.0.5:6379/0", stdout="dir\n/var/lib/redis\n"
        )
        self.assertEqual(remote.returncode, 6, remote.stderr)
        local = self.run_script(
            "-u", "redis://localhost:6379/0", stdout="dir\n/var/lib/redis\n"
        )
        self.assertEqual(local.returncode, 0, local.stderr)
        for uri in (
            "redis://localhost?db=0",
            "rediss://127.0.0.1#frag",
            "redis://[::1]?db=0",
        ):
            with self.subTest(uri=uri):
                res = self.run_script(
                    "-u", uri, stdout="dir\n/var/lib/redis\n"
                )
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertEqual(res.stderr, "")
        remote_q = self.run_script(
            "-u", "redis://10.0.0.5?db=0", stdout="dir\n/var/lib/redis\n"
        )
        self.assertEqual(remote_q.returncode, 6, remote_q.stderr)
        self.assertIn("remote host 10.0.0.5;", remote_q.stderr)
        for scheme in ("redis+unix:///run/redis.sock", "unix:///run/redis.sock"):
            with self.subTest(scheme=scheme):
                rejected = self.run_script(
                    "-u", scheme, stdout="dir\n/var/lib/redis\n"
                )
                self.assertEqual(rejected.returncode, 64, rejected.stderr)
                self.assertIn("unsupported URI scheme", rejected.stderr)

    def test_uri_schemes_are_case_insensitive(self):
        for scheme in ("redis", "REDIS", "ReDiS", "rediss", "REDISS", "rEdIsS"):
            with self.subTest(scheme=scheme):
                uri = scheme + "://localhost:6379/0"
                result = self.run_script("-u", uri, stdout="dir\n/var/lib/redis\n")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "/var/lib/redis\n")
                self.assertEqual(result.stderr, "")
                self.assertEqual(
                    self.argv_file.read_text(encoding="utf-8").splitlines(),
                    ["-u", uri, "--raw", "CONFIG", "GET", "dir"],
                )

    def test_mixed_case_remote_and_ipv6_uris(self):
        remote = self.run_script(
            "-u", "rEdIs://10.0.0.5:6379/0", stdout="dir\n/var/lib/redis\n"
        )
        self.assertEqual(remote.returncode, 6, remote.stderr)
        self.assertIn("remote host 10.0.0.5", remote.stderr)
        for uri in (
            "REDIS://[::1]:6379/0",
            "ReDiS://localhost?db=0",
            "REDISS://127.0.0.1#frag",
        ):
            with self.subTest(uri=uri):
                res = self.run_script("-u", uri, stdout="dir\n/var/lib/redis\n")
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertEqual(res.stderr, "")

    def test_mixed_case_uri_password_is_rejected(self):
        result = self.run_script(
            "-u", "REDIS://:secret@localhost:6379/0", stdout="dir\n/var/lib/redis\n"
        )
        self.assertEqual(result.returncode, 64, result.stderr)
        self.assertIn("REDISCLI_AUTH", result.stderr)
        self.assertNotIn("secret", result.stderr)
        self.assertFalse(self.argv_file.exists())

    def test_unsupported_or_missing_uri_scheme_is_rejected(self):
        for uri in (
            "http://localhost:6379/0",
            "REDIS+UNIX:///tmp/redis.sock",
            "REDIS:/localhost:6379/0",
        ):
            with self.subTest(uri=uri):
                result = self.run_script("-u", uri, stdout="dir\n/var/lib/redis\n")
                self.assertEqual(result.returncode, 64, result.stderr)
                self.assertIn("unsupported URI scheme", result.stderr)
                self.assertFalse(self.argv_file.exists())

    def test_host_userinfo_is_rejected_and_option_values_are_skipped(self):
        for value in ("user:secret@10.0.0.5", "-a=secret"):
            with self.subTest(value=value):
                rejected = self.run_script(
                    "-h", value, stdout="dir\n/var/lib/redis\n"
                )
                self.assertEqual(rejected.returncode, 64, rejected.stderr)
                self.assertIn("invalid host value", rejected.stderr)
                self.assertNotIn("secret", rejected.stderr)
        local = self.run_script(
            "--user", "-h", "-p", "6380", stdout="dir\n/var/lib/redis\n"
        )
        self.assertEqual(local.returncode, 0, local.stderr)
        self.assertEqual(local.stderr, "")

    def test_empty_dir_value_is_unexpected(self):
        result = self.run_script(stdout="dir\n\n")
        self.assertEqual(result.returncode, 5, result.stderr)
        self.assertIn("empty", result.stderr)

    def test_errcode_mode_classifies_stderr(self):
        result = self.run_script(
            "-e",
            stdout="",
            stderr="NOAUTH Authentication required.\n",
            exit_code=1,
        )
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn("REDISCLI_AUTH", result.stderr)

    @unittest.skipIf(
        sys.version_info < (3, 8),
        "feature_version tuples need Python 3.8+",
    )
    def test_script_keeps_python36_syntax(self):
        source = SCRIPT.read_text(encoding="utf-8")
        ast.parse(source, filename=str(SCRIPT), feature_version=(3, 6))
        self.assertNotIn("capture_output", source)
        self.assertNotIn("text=True", source)


class DocumentedBlockTest(PersistenceDirTestBase):
    def test_auth_error_with_a_path_and_exit_zero_skips_df(self) -> None:
        result = self.run_block(
            stdout="dir\n/var/lib/redis\n", stderr="Warning: AUTH failed\n", exit_code=0
        )
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn("REDISCLI_AUTH", result.stderr)
        self.assertEqual(self.df_calls(), [])

    def test_failed_client_with_a_path_does_not_run_df(self) -> None:
        result = self.run_block(
            stdout="dir\n/var/lib/redis\n", stderr="connection lost\n", exit_code=1
        )
        self.assertEqual(result.returncode, 5, result.stderr)
        self.assertIn("connection lost", result.stderr)
        self.assertEqual(self.df_calls(), [])

    def test_absolute_dir_runs_df_on_the_server_path(self):
        result = self.run_block(stdout="dir\n/var/lib/redis\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.df_calls(), ["-h /var/lib/redis"])
        self.assertNotIn("CONFIG unavailable", result.stdout + result.stderr)

    def test_extra_reply_rows_do_not_run_df(self):
        result = self.run_block(stdout="dir\n/data\ndbfilename\ndump.rdb\n")
        self.assertEqual(result.returncode, 5, result.stderr)
        self.assertIn("unexpected reply", result.stderr)
        self.assertEqual(self.df_calls(), [])

    def test_noauth_is_reported_instead_of_config_unavailable(self):
        result = self.run_block(stdout="NOAUTH Authentication required.\n\n")
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn("REDISCLI_AUTH", result.stderr)
        self.assertNotIn("CONFIG unavailable", result.stdout + result.stderr)
        self.assertEqual(self.df_calls(), [])

    def test_noperm_is_reported_instead_of_config_unavailable(self):
        result = self.run_block(
            stdout="NOPERM this user has no permissions to run the 'config' command\n\n"
        )
        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertIn("INFO", result.stderr)
        self.assertNotIn("CONFIG unavailable", result.stdout + result.stderr)
        self.assertEqual(self.df_calls(), [])

    def test_connection_failure_is_reported(self):
        result = self.run_block(
            stdout="",
            stderr="Could not connect to Redis at 127.0.0.1:6379: Connection refused\n",
            exit_code=1,
        )
        self.assertEqual(result.returncode, 5, result.stderr)
        self.assertIn("Connection refused", result.stderr)
        self.assertEqual(self.df_calls(), [])

    def test_docs_reference_the_helper(self):
        skill = SKILL.read_text(encoding="utf-8")
        quickref = QUICKREF.read_text(encoding="utf-8")
        checklist = CHECKLIST.read_text(encoding="utf-8")
        self.assertIn("redis_persistence_dir.py", skill)
        self.assertIn("redis_persistence_dir.py", quickref)
        self.assertIn("redis_persistence_dir.py", checklist)
        self.assertNotIn("CONFIG GET dir | tail -1", skill)
        self.assertNotIn("CONFIG GET dir \\| tail -1", quickref)
        for doc in (skill, quickref):
            (line,) = (
                row
                for row in doc.splitlines()
                if "redis_persistence_dir.py" in row and "df -h" in row
            )
            self.assertIn("--for-df", line)


if __name__ == "__main__":
    unittest.main()
