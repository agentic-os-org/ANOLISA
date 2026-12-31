# SPDX-License-Identifier: Apache-2.0
"""Edge-case regression tests for mysql_replica_status.sh (CRLF, NUL, blank rows, duplicate headers)."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1] / "devops/mysql-admin"
HELPER = SKILL / "scripts/mysql_replica_status.sh"
HEADER = (
    "Source_Host\tReplica_IO_Running\tReplica_SQL_Running\tSeconds_Behind_Source"
    "\tLast_IO_Error\tLast_SQL_Error\tChannel_Name\n"
)
ROWS = (
    "one\tYes\tYes\t0\t\t\teast\n"
    "two\tConnecting\tNo\tNULL\tread failed\tapply failed\twest\n"
)


def _find_bash() -> str | None:
    return shutil.which("bash")


@unittest.skipUnless(
    os.name == "posix" and _find_bash() and shutil.which("awk"),
    "requires POSIX Bash and awk",
)
class ReplicaStatusEdgeTests(unittest.TestCase):
    def _run_raw(
        self,
        *args: str,
        payload: bytes,
        rc: int = 0,
        lastpipe: bool = False,
        shell_fn: str | None = None,
    ) -> subprocess.CompletedProcess[bytes]:
        bash = _find_bash()
        assert bash is not None
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            reply_file = root / "reply.bin"
            reply_file.write_bytes(payload)
            if shell_fn is None:
                stub = root / "mysql"
                stub.write_text(
                    "#!/bin/sh\n"
                    'cat "$REPLY_FILE"\n'
                    'if [ "$RC" -ne 0 ]; then echo "query failed" >&2; fi\n'
                    'exit "$RC"\n',
                    encoding="utf-8",
                )
                stub.chmod(0o755)
                cmd = [bash, "--noprofile", "--norc", str(HELPER), *args]
                env = {
                    "PATH": f"{directory}:/usr/bin:/bin",
                    "REPLY_FILE": str(reply_file),
                    "RC": str(rc),
                }
            else:
                prefix = "shopt -s lastpipe; " if lastpipe else ""
                script_code = (
                    f'{prefix}{shell_fn}; '
                    f'bash_helper() {{ set -- "$@"; source "{HELPER}"; }}; '
                    f'bash_helper "$@"'
                )
                cmd = [bash, "--noprofile", "--norc", "-c", script_code, "bash", *args]
                env = {
                    **os.environ,
                    "REPLY_FILE": str(reply_file),
                    "RC": str(rc),
                }
            return subprocess.run(
                cmd,
                cwd=directory,
                capture_output=True,
                timeout=10,
                check=False,
                env=env,
            )

    def test_crlf_output_parses_across_all_modes_and_unnamed_channel(self) -> None:
        cases = (
            (
                "mysql",
                (HEADER + "one\tYes\tYes\t0\t\t\t\n" + ROWS).replace("\n", "\r\n"),
                [
                    "Channel\tReplica_IO_Running\tReplica_SQL_Running\tSeconds_Behind_Source\tLast_IO_Error\tLast_SQL_Error",
                    "(default)\tYes\tYes\t0\t\t",
                    "east\tYes\tYes\t0\t\t",
                    "west\tConnecting\tNo\tNULL\tread failed\tapply failed",
                ],
            ),
            (
                "mysql-legacy",
                (
                    "Channel_Name\tSlave_IO_Running\tSlave_SQL_Running"
                    "\tSeconds_Behind_Master\tLast_IO_Error\tLast_SQL_Error\r\n"
                    "\tYes\tYes\t5\t\tapply err\r\n"
                ),
                [
                    "Channel\tSlave_IO_Running\tSlave_SQL_Running\tSeconds_Behind_Master\tLast_IO_Error\tLast_SQL_Error",
                    "(default)\tYes\tYes\t5\t\tapply err",
                ],
            ),
            (
                "mariadb",
                (
                    "Connection_name\tSlave_IO_Running\tSlave_SQL_Running"
                    "\tSeconds_Behind_Master\tLast_IO_Error\tLast_SQL_Error\r\n"
                    "orders\tYes\tNo\tNULL\tio err\tsql err\r\n"
                ),
                [
                    "Channel\tSlave_IO_Running\tSlave_SQL_Running\tSeconds_Behind_Master\tLast_IO_Error\tLast_SQL_Error",
                    "orders\tYes\tNo\tNULL\tio err\tsql err",
                ],
            ),
        )
        for mode, text, expected_lines in cases:
            with self.subTest(mode=mode):
                result = self._run_raw(mode, payload=text.encode("utf-8"))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn(b"\r", result.stdout)
                self.assertEqual(
                    result.stdout.decode("utf-8").splitlines(),
                    expected_lines,
                )

    def test_empty_crlf_reports_no_rows(self) -> None:
        for payload in (b"", b"\n", b"\r\n"):
            with self.subTest(payload=payload):
                result = self._run_raw("mysql", payload=payload)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(b"No replication status rows", result.stdout)

    def test_embedded_nul_and_shell_function_exec_exit_are_rejected(self) -> None:
        payload = (HEADER + "one\tYes\x00No\tYes\t0\t\t\teast\n").encode("utf-8")
        result = self._run_raw("mysql", payload=payload)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stdout, b"")
        self.assertIn(b"unexpected replication status output", result.stderr)

        for name, fn_def in (
            ("exec_nul", 'mysql() { exec "$(type -P cat)" "$REPLY_FILE"; }'),
            ("exit_nul", 'mysql() { cat "$REPLY_FILE"; exit 0; }'),
        ):
            for lastpipe in (False, True):
                with self.subTest(case=name, lastpipe=lastpipe):
                    res = self._run_raw(
                        "mysql", payload=payload, lastpipe=lastpipe, shell_fn=fn_def
                    )
                    self.assertEqual(res.returncode, 1, res.stderr)
                    self.assertEqual(res.stdout, b"")
                    self.assertIn(b"unexpected replication status output", res.stderr)

    def test_nul_does_not_mask_nonzero_client_exit(self) -> None:
        payload = (HEADER + "one\tYes\x00" + "x" * 100000 + "\tYes\t0\t\t\teast\n").encode(
            "utf-8"
        )
        result = self._run_raw("mysql", payload=payload, rc=7)
        self.assertEqual(result.returncode, 7)
        self.assertEqual(result.stdout, b"")
        self.assertIn(b"query failed", result.stderr)

    def test_trailing_blank_rows_and_duplicate_required_headers_are_rejected(self) -> None:
        bad_payloads = (
            ("trailing_blank_lf", (HEADER + ROWS + "\n").encode("utf-8")),
            ("trailing_blank_crlf", (HEADER + ROWS + "\n").replace("\n", "\r\n").encode("utf-8")),
            ("double_blank_only", b"\n\n"),
            (
                "duplicate_channel",
                (
                    HEADER.rstrip("\n") + "\tChannel_Name\n"
                    + "one\tYes\tYes\t0\t\t\teast\twest\n"
                ).encode("utf-8"),
            ),
            (
                "duplicate_io_running",
                (
                    HEADER.rstrip("\n") + "\tSlave_IO_Running\n"
                    + "one\tYes\tYes\t0\t\t\teast\tNo\n"
                ).encode("utf-8"),
            ),
            (
                "duplicate_last_sql_error",
                (
                    HEADER.rstrip("\n") + "\tLast_SQL_Error\n"
                    + "one\tYes\tYes\t0\t\t\teast\terr\n"
                ).encode("utf-8"),
            ),
        )
        for label, payload in bad_payloads:
            with self.subTest(label=label):
                result = self._run_raw("mysql", payload=payload)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(result.stdout, b"")
                self.assertIn(b"unexpected replication status output", result.stderr)


if __name__ == "__main__":
    unittest.main()
