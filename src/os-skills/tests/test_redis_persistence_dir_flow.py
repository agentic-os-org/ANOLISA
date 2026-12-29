"""Exercise the documented disk check with a host followed by a partial URI."""

import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parents[1] / "devops" / "redis-admin"
REMOTE = ("-h", "cache.example", "-u", "redis:///2")
DIRECTORY = b"/srv/redis data"
REPLY = b"dir\n" + DIRECTORY + b"\n"

CLI_STUB = """#!/bin/sh
printf '%s' "$REPLY"
printf '%s' "$DIAGNOSTIC" >&2
exit "$STATUS"
"""

DF_STUB = r"""#!/bin/sh
printf '%s\0' "$@" >> df.calls
"""


def disk_check() -> str:
    """Insert the caller's connection arguments into the published command."""
    lines = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8").splitlines()
    (step,) = (
        line for line in lines if "redis_persistence_dir.py" in line and "df -h" in line
    )
    step = step.replace("<skill-dir>", shlex.quote(str(SKILL_DIR)))
    return step.replace("--for-df", '--for-df "$@"')


class PersistenceDiskCheckTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.bin = Path(temp.name)
        self.calls = self.bin / "df.calls"
        (self.bin / "python3").symlink_to(sys.executable)
        for name, source in (("redis-cli", CLI_STUB), ("df", DF_STUB)):
            stub = self.bin / name
            stub.write_text(source, encoding="utf-8")
            stub.chmod(0o755)

    def run_check(
        self,
        *args: str,
        reply: bytes = REPLY,
        diagnostic: str = "",
        status: int = 0,
    ) -> subprocess.CompletedProcess:
        if self.calls.exists():
            self.calls.unlink()
        return subprocess.run(
            ["/bin/bash", "-c", disk_check(), "check-disk", *args],
            cwd=self.bin,
            env={
                "PATH": str(self.bin),
                "PYTHONUTF8": "1",
                "PYTHONDONTWRITEBYTECODE": "1",
                "REPLY": reply.decode("utf-8"),
                "DIAGNOSTIC": diagnostic,
                "STATUS": str(status),
            },
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    def assert_remote_skip(
        self,
        *args: str,
        host: str = "cache.example",
        path: bytes = DIRECTORY,
        reply: bytes = REPLY,
        diagnostic: str = "",
    ) -> None:
        result = self.run_check(*args, reply=reply, diagnostic=diagnostic)
        self.assertFalse(self.calls.exists(), "df ran on the client")
        self.assertEqual(result.returncode, 6, result.stderr)
        self.assertEqual(result.stdout, b"")
        self.assertIn(path + b" on remote host " + host.encode() + b";", result.stderr)
        self.assertIn(b"run df -h", result.stderr)

    def assert_local_check(self, *args: str) -> None:
        result = self.run_check(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, b"")
        self.assertEqual(self.calls.read_bytes(), b"-h\0" + DIRECTORY + b"\0")

    def test_same_database_uri_uses_default_or_selected_host(self) -> None:
        self.assert_local_check("-u", "redis:///2")
        self.assert_remote_skip(*REMOTE)

    def test_same_path_on_client_does_not_prove_server_free_space(self) -> None:
        path = str(self.bin).encode()
        self.assert_remote_skip(*REMOTE, reply=b"dir\n" + path + b"\n", path=path)

    def test_later_host_switch_back_to_local_allows_df(self) -> None:
        self.assert_local_check(*REMOTE, "-h", "localhost.")
        self.assert_remote_skip(*REMOTE, "-p", "6381")

    def test_later_explicit_uri_can_select_loopback(self) -> None:
        source = ("-u", "redis://cache.example:6379/0")
        self.assert_local_check(*source, "-u", "redis://[::1]:6379/2")
        self.assert_remote_skip(*source, "-u", "redis:///2")

    def test_socket_takes_precedence_only_when_specified(self) -> None:
        socket = ("-s", "/run/redis/redis.sock")
        self.assert_local_check(*socket, *REMOTE)
        self.assert_local_check(*REMOTE, *socket)
        self.assert_remote_skip(*REMOTE)

    def test_tls_database_selection_keeps_the_remote_ipv6_target(self) -> None:
        self.assert_remote_skip(
            "-u",
            "rediss://[2001:db8::8]:6380/1",
            "-u",
            "rediss://reader:@/2",
            "--tls",
            host="2001:db8::8",
        )

    def test_database_only_uri_after_loopback_host_stays_local(self) -> None:
        self.assert_local_check("-u", "redis://cache.example/0", "-h", "127.0.0.1")
        self.assert_local_check(
            "-u",
            "redis://cache.example/0",
            "-h",
            "127.0.0.1",
            "-u",
            "redis:///3",
        )

    def test_repeated_uri_hosts_use_the_last_non_empty_authority(self) -> None:
        self.assert_remote_skip(
            "-u",
            "redis://first.example:6379/0",
            "-u",
            "redis://second.example:6380/1",
            "-u",
            "redis:///2",
            host="second.example",
        )

if __name__ == "__main__":
    unittest.main()
