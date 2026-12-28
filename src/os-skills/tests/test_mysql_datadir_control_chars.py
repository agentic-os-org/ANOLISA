"""Regression tests for control characters in mysql_datadir.sh output."""

from __future__ import annotations

import os
import shutil
import subprocess
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1] / "devops/mysql-admin"
BASH = shutil.which("bash") or "/bin/bash"
HELPER = 'bash "<skill-dir>/scripts/mysql_datadir.sh"'
STUBS = r"""
bash() { "$BASH_BIN" "$@"; }
mysql() { printf '%s' "$ROW"; return 0; }
export -f bash mysql
"""


def run_check(row: str) -> subprocess.CompletedProcess[bytes]:
    command = HELPER.replace("<skill-dir>", "$SKILL_DIR")
    return subprocess.run(
        [BASH, "--noprofile", "--norc", "-c", STUBS + command],
        env={
            "PATH": "/dev/null",
            "SKILL_DIR": str(SKILL),
            "BASH_BIN": BASH,
            "ROW": row,
        },
        capture_output=True,
        timeout=5,
    )


def run_check_bytes(row: bytes) -> subprocess.CompletedProcess[bytes]:
    command = HELPER.replace("<skill-dir>", "$SKILL_DIR")
    env = {
        b"PATH": b"/dev/null",
        b"SKILL_DIR": os.fsencode(SKILL),
        b"BASH_BIN": os.fsencode(BASH),
        b"ROW": row,
    }
    return subprocess.run(
        [
            os.fsencode(BASH),
            b"--noprofile",
            b"--norc",
            b"-c",
            STUBS.encode("utf-8") + command.encode("utf-8"),
        ],
        env=env,
        capture_output=True,
        timeout=5,
    )


class MysqlDatadirControlCharTests(unittest.TestCase):
    def assert_rejected(self, row: str) -> None:
        result = run_check(row)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stdout, b"")
        self.assertIn(b"expected one absolute path from @@datadir", result.stderr)

    def test_rejects_c0_controls_and_del(self) -> None:
        for row in (
            "/srv/db\x01",
            "/srv/db\x1b[31m",
            "/srv/db\x1f",
            "/srv/db\x7f",
        ):
            with self.subTest(row=row):
                self.assert_rejected(row)

    def test_rejects_c1_controls(self) -> None:
        for row in (
            "/srv/db\u0080",
            "/srv/db\u0085data",
            "/srv/db\u009f",
        ):
            with self.subTest(row=row):
                self.assert_rejected(row)

    def test_rejects_controls_after_line_ending_strip(self) -> None:
        for row in (
            "/srv/db\x1b\n",
            "/srv/db\u0085\r\n",
            "/srv/db\x7f\n",
        ):
            with self.subTest(row=row):
                self.assert_rejected(row)

    def test_rejects_nul_bytes_before_command_substitution(self) -> None:
        for payload in ("/srv/db\\0\n", "/srv/db\\0x\n"):
            with self.subTest(payload=payload):
                command = HELPER.replace("<skill-dir>", "$SKILL_DIR")
                stub = 'bash() { "$BASH_BIN" "$@"; }\nmysql() { printf \'%b\' "' + payload + '"; }\nexport -f bash mysql\n'
                result = subprocess.run(
                    [BASH, "--noprofile", "--norc", "-c", stub + command],
                    env={
                        "PATH": "/dev/null",
                        "SKILL_DIR": str(SKILL),
                        "BASH_BIN": BASH,
                    },
                    capture_output=True,
                    timeout=5,
                )
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(result.stdout, b"")
                self.assertIn(b"expected one absolute path from @@datadir", result.stderr)

    def test_rejects_nul_with_trailing_output_without_sigpipe(self) -> None:
        command = HELPER.replace("<skill-dir>", "$SKILL_DIR")
        stub = (
            'bash() { "$BASH_BIN" "$@"; }\n'
            'mysql() { printf \'/srv/db\\0\'; printf \'%*s\' 100000 \'\'; }\n'
            'export -f bash mysql\n'
        )
        result = subprocess.run(
            [BASH, "--noprofile", "--norc", "-c", stub + command],
            env={
                "PATH": "/dev/null",
                "SKILL_DIR": str(SKILL),
                "BASH_BIN": BASH,
            },
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stdout, b"")
        self.assertIn(b"expected one absolute path from @@datadir", result.stderr)
        self.assertNotIn(b"mysql exit 141", result.stderr)

    def test_allows_tab_and_valid_utf8(self) -> None:
        for row in (
            "/srv/db\tdata\n",
            "/srv/db\u00a0data\n",
            "/srv/db\u4e2d\u6587\n",
            "/srv/db one/[prod] */\n",
        ):
            with self.subTest(row=row):
                result = run_check(row)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, b"")
                self.assertEqual(result.stdout, row.rstrip("\n").encode("utf-8") + b"\n")

    def test_preserves_line_ending_handling(self) -> None:
        for row in ("/srv/db", "/srv/db\n", "/srv/db\r\n"):
            with self.subTest(row=row):
                result = run_check(row)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, b"/srv/db\n")
        for row in ("/srv/db\r", "/srv/db\n\n", "/srv/db\r\n\r\n"):
            with self.subTest(row=row):
                self.assert_rejected(row)

    @unittest.skipUnless(os.name == "posix", "raw byte argv requires POSIX")
    def test_rejects_raw_c1_and_invalid_utf8_bytes(self) -> None:
        for row in (
            b"/srv/db\x80\n",
            b"/srv/db\x9f\n",
            b"/srv/db\xc2\n",
            b"/srv/db\xe0\x80\x80\n",
            b"/srv/db\xed\xa0\x80\n",
        ):
            with self.subTest(row=row):
                result = run_check_bytes(row)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(result.stdout, b"")
                self.assertIn(b"expected one absolute path from @@datadir", result.stderr)

    @unittest.skipUnless(os.name == "posix", "raw byte argv requires POSIX")
    def test_accepts_valid_multibyte_utf8_bytes(self) -> None:
        result = run_check_bytes(b"/srv/db\xc3\xa9\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"/srv/db\xc3\xa9\n")


if __name__ == "__main__":
    unittest.main()
