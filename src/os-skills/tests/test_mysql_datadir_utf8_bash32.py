#!/usr/bin/env python3
"""Bash 3.2 signed-byte compatibility for mysql_datadir.sh UTF-8 validation."""

from __future__ import annotations

import os
import shutil
import subprocess
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1] / "devops" / "mysql-admin"
BASH = shutil.which("bash") or "/bin/bash"
HELPER = 'bash "<skill-dir>/scripts/mysql_datadir.sh"'

# Bash 3.2's printf "%d" "'<byte>" returns a signed char (-128..-65 for
# continuation bytes). Shadow printf with that behavior to exercise the
# validator on every host without requiring an old Bash binary.
STUBS = r"""
printf() {
    if [ "$#" -ge 2 ] && [ "$1" = "%d" ] && [[ "$2" == \'* ]]; then
        local char="${2#\'}" code
        code=$(builtin printf '%d' "'$char")
        if [ "$code" -ge 128 ]; then
            code=$((code - 256))
        fi
        builtin printf '%d' "$code"
        return
    fi
    builtin printf "$@"
}
bash() { "$BASH_BIN" "$@"; }
mysql() { printf '%s' "$ROW"; return 0; }
export -f bash mysql printf
"""


def run_check(row: str | bytes) -> subprocess.CompletedProcess[bytes]:
    command = HELPER.replace("<skill-dir>", "$SKILL_DIR")
    stubs = STUBS
    if isinstance(row, bytes):
        env = {
            b"PATH": b"/dev/null",
            b"SKILL_DIR": os.fsencode(SKILL),
            b"BASH_BIN": os.fsencode(BASH),
            b"ROW": row,
        }
        argv = [
            os.fsencode(BASH),
            b"--noprofile",
            b"--norc",
            b"-c",
            stubs.encode("utf-8") + command.encode("utf-8"),
        ]
    else:
        env = {
            "PATH": "/dev/null",
            "SKILL_DIR": str(SKILL),
            "BASH_BIN": BASH,
            "ROW": row,
        }
        argv = [BASH, "--noprofile", "--norc", "-c", stubs + command]
    return subprocess.run(argv, env=env, capture_output=True, timeout=10)


class MysqlDatadirBash32Tests(unittest.TestCase):
    def test_valid_constrained_utf8_paths_survive_signed_printf(self) -> None:
        for row in (
            "/srv/db/\u0905",
            "/srv/db/\ud55c",
            "/srv/db/\U0001f600",
            "/srv/db/\U0010ffff",
        ):
            with self.subTest(row=row):
                result = run_check(row)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, row.encode("utf-8") + b"\n")
                self.assertEqual(result.stderr, b"")

    def test_valid_ascii_tab_and_three_byte_utf8_still_work(self) -> None:
        for row in (
            "/srv/db\tdata",
            "/srv/db\u00a0data",
            "/srv/db\u4e2d\u6587",
        ):
            with self.subTest(row=row):
                result = run_check(row)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, row.encode("utf-8") + b"\n")
                self.assertEqual(result.stderr, b"")

    @unittest.skipIf(os.name == "nt", "raw byte argv requires POSIX")
    def test_invalid_utf8_still_rejected_with_signed_printf(self) -> None:
        for row in (
            b"/srv/db\x80\n",
            b"/srv/db\xc2\n",
            b"/srv/db\xe0\x80\x80\n",
            b"/srv/db\xed\xa0\x80\n",
            b"/srv/db\xf0\x80\x80\x80\n",
            b"/srv/db\xf4\x90\x80\x80\n",
        ):
            with self.subTest(row=row):
                result = run_check(row)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(result.stdout, b"")
                self.assertIn(b"expected one absolute path from @@datadir", result.stderr)

    def test_controls_still_rejected_with_signed_printf(self) -> None:
        for row in ("/srv/db\x01", "/srv/db\x7f", "/srv/db\u0080", "/srv/db\u0085"):
            with self.subTest(row=row):
                result = run_check(row)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(result.stdout, b"")
                self.assertIn(b"expected one absolute path from @@datadir", result.stderr)


if __name__ == "__main__":
    unittest.main()
