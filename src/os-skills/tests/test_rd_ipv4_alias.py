"""Offline tests for Redis persistence disk checks with numeric IPv4 hosts."""

import importlib.util
import io
import socket
import subprocess
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Tuple
from unittest.mock import patch

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "devops"
    / "redis-admin"
    / "scripts"
    / "redis_persistence_dir.py"
)
SPEC = importlib.util.spec_from_file_location("redis_persistence_dir", SCRIPT)
helper = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(helper)


def ipv4(address: str) -> Tuple[int, int, int, str, Tuple[str, int]]:
    return socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, 0)


class NumericIPv4Test(unittest.TestCase):
    def run_helper(
        self, *args: str, reply: bytes = b"dir\n/srv/data\n"
    ) -> Tuple[int, str, str]:
        stdout = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        stderr = io.StringIO()
        result = subprocess.CompletedProcess(["redis-cli"], 0, reply, b"")
        with patch.object(subprocess, "run", return_value=result) as cli:
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = helper.main(list(args))
        stdout.flush()
        cli.assert_called_once()
        self.assertEqual(
            cli.call_args[0][0], ["redis-cli", *args, "--raw", "CONFIG", "GET", "dir"]
        )
        return code, stdout.buffer.getvalue().decode("utf-8"), stderr.getvalue()

    def test_loopback_forms_allow_local_disk_check(self) -> None:
        for host, address in (
            ("127.1", "127.0.0.1"),
            ("2130706433", "127.0.0.1"),
            ("127.0.2", "127.0.0.2"),
            ("127.65537", "127.1.0.1"),
            ("0177.1", "127.0.0.1"),
            ("0x7F000001", "127.0.0.1"),
        ):
            with self.subTest(host=host), patch.object(
                socket, "getaddrinfo", return_value=[ipv4(address)]
            ) as resolve:
                self.assertEqual(self.run_helper("-h", host), (0, "/srv/data\n", ""))
                resolve.assert_called_once_with(
                    host,
                    None,
                    family=socket.AF_INET,
                    type=socket.SOCK_STREAM,
                    flags=socket.AI_NUMERICHOST,
                )

    def test_uris_use_only_the_host_for_classification(self) -> None:
        for uri in ("redis://127.1:6379/0", "rediss://127.1:6380/2"):
            with self.subTest(uri=uri), patch.object(
                socket, "getaddrinfo", return_value=[ipv4("127.0.0.1")]
            ) as resolve:
                self.assertEqual(self.run_helper("-u", uri), (0, "/srv/data\n", ""))
                self.assertEqual(resolve.call_args[0][0], "127.1")

    def test_duplicate_unspecified_address_obeys_existing_local_rule(self) -> None:
        records = [ipv4("0.0.0.0"), ipv4("0.0.0.0")]
        with patch.object(socket, "getaddrinfo", return_value=records):
            self.assertEqual(self.run_helper("-h", "0"), (0, "/srv/data\n", ""))

    def test_remote_alias_keeps_original_host_in_diagnostic(self) -> None:
        for host, address in (
            ("3221225985", "192.0.2.1"),
            ("192.513", "192.0.2.1"),
            ("0127.1", "87.0.0.1"),
            ("127", "0.0.0.127"),
        ):
            with self.subTest(host=host), patch.object(
                socket, "getaddrinfo", return_value=[ipv4(address)]
            ):
                code, out, err = self.run_helper("-u", f"redis://{host}:6379/0")
                self.assertEqual((code, out), (6, "/srv/data\n"))
                self.assertIn(f"remote host {host}", err)
                self.assertIn("df -h", err)

    def test_platform_rejection_keeps_remote_exit(self) -> None:
        for error in (socket.gaierror("unsupported"), UnicodeError("label too long")):
            with self.subTest(error=error), patch.object(
                socket, "getaddrinfo", side_effect=error
            ):
                code, out, err = self.run_helper("-h", "127.1")
                self.assertEqual((code, out), (6, "/srv/data\n"))
                self.assertIn("remote host 127.1", err)

        with patch.object(socket, "AI_NUMERICHOST", None):
            code, out, err = self.run_helper("-h", "127.1")
            self.assertEqual((code, out), (6, "/srv/data\n"))
            self.assertIn("remote host 127.1", err)

    def test_empty_invalid_or_conflicting_results_stay_remote(self) -> None:
        local = ipv4("127.0.0.1")
        remote = ipv4("192.0.2.1")
        for records in (
            [],
            [ipv4("invalid")],
            [local, remote],
            [remote, local],
            [local, ipv4("127.0.0.2")],
            [(socket.AF_INET6, socket.SOCK_STREAM, 0, "", ("::1", 0, 0, 0))],
        ):
            with self.subTest(records=records), patch.object(
                socket, "getaddrinfo", return_value=records
            ):
                self.assertEqual(self.run_helper("-h", "127.1")[0], 6)

    def test_non_numeric_or_malformed_hosts_skip_resolver(self) -> None:
        hosts = (
            "cache.example",
            "127.1.example",
            ".127.1",
            "127..1",
            "127.1.",
            "127.0.0.0.1",
            "127.1 ",
            "+2130706433",
            "１２７.１",
            "0x7g.1",
        )
        with patch.object(socket, "getaddrinfo") as resolve:
            for host in hosts:
                with self.subTest(host=host):
                    self.assertEqual(self.run_helper("-h", host)[0], 6)
            resolve.assert_not_called()

    def test_standard_targets_skip_numeric_fallback(self) -> None:
        with patch.object(socket, "getaddrinfo") as resolve:
            for host in ("localhost.", "127.0.0.1", "0.0.0.0", "::1", "::ffff:127.0.0.1"):
                with self.subTest(host=host):
                    self.assertEqual(self.run_helper("-h", host)[0], 0)
            for host in ("192.0.2.1", "2001:db8::1", "::ffff:192.0.2.1"):
                with self.subTest(host=host):
                    self.assertEqual(self.run_helper("-h", host)[0], 6)
            resolve.assert_not_called()

    def test_relative_path_skips_host_check(self) -> None:
        with patch.object(socket, "getaddrinfo") as resolve:
            code, out, _ = self.run_helper("-h", "127.1", reply=b"dir\ndata\n")
            self.assertEqual((code, out), (2, ""))
            resolve.assert_not_called()

    def test_platform_short_form_without_dns(self) -> None:
        try:
            records = socket.getaddrinfo(
                "127.1", None, socket.AF_INET, socket.SOCK_STREAM, 0, socket.AI_NUMERICHOST
            )
        except socket.gaierror:
            self.skipTest("Platform rejects abbreviated IPv4 literals")
        self.assertEqual({entry[4][0] for entry in records}, {"127.0.0.1"})
        self.assertEqual(self.run_helper("-h", "127.1"), (0, "/srv/data\n", ""))


if __name__ == "__main__":
    unittest.main()
