#!/usr/bin/env python3
"""Bash 3.2 signed-byte compatibility for install-openclaw.sh validation."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path

INSTALLER = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "install-openclaw"
    / "scripts"
    / "install-openclaw.sh"
)
BASH = shutil.which("bash") or "/bin/bash"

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
"""


def load_validator() -> str:
    text = INSTALLER.read_text(encoding="utf-8")
    match = re.search(r"^has_control_chars\(\) \{\n.*?^\}\n", text, re.M | re.S)
    if match is None:
        raise AssertionError("has_control_chars not found in installer")
    return match.group(0)


def run_check(value: str | bytes) -> subprocess.CompletedProcess[bytes]:
    body = (
        STUBS
        + load_validator()
        + '\nif has_control_chars "$TEST_VALUE"; then exit 1; else exit 0; fi\n'
    )
    if isinstance(value, bytes):
        env = {b"PATH": b"/dev/null", b"LC_ALL": b"C", b"TEST_VALUE": value}
        argv = [
            os.fsencode(BASH),
            b"--noprofile",
            b"--norc",
            b"-c",
            body.encode("utf-8"),
        ]
    else:
        env = {"PATH": "/dev/null", "LC_ALL": "C", "TEST_VALUE": value}
        argv = [BASH, "--noprofile", "--norc", "-c", body]
    return subprocess.run(argv, env=env, capture_output=True, timeout=10)


class OpenClawUnicodeBash32Tests(unittest.TestCase):
    def test_valid_constrained_utf8_values_survive_signed_printf(self) -> None:
        for row in (
            "provider-\u0905",
            "provider-\ud55c",
            "provider-\U0001f600",
            "provider-\U0010ffff",
        ):
            with self.subTest(row=row):
                result = run_check(row)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, b"")
                self.assertEqual(result.stderr, b"")

    def test_valid_ascii_nbsp_and_three_byte_utf8_still_work(self) -> None:
        for row in ("provider-abc", "provider-\u00a0data", "provider-\u4e2d\u6587"):
            with self.subTest(row=row):
                result = run_check(row)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, b"")
                self.assertEqual(result.stderr, b"")

    def test_controls_still_rejected_with_signed_printf(self) -> None:
        for row in ("\x01", "\t", "\x7f", "\u0080", "\u0085"):
            with self.subTest(row=row):
                result = run_check(row)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(result.stdout, b"")
                self.assertEqual(result.stderr, b"")

    @unittest.skipIf(os.name == "nt", "raw byte env requires POSIX")
    def test_invalid_utf8_still_rejected_with_signed_printf(self) -> None:
        for row in (
            b"provider-\x80",
            b"provider-\xc2",
            b"provider-\xe0\x80\x80",
            b"provider-\xed\xa0\x80",
            b"provider-\xf0\x80\x80\x80",
            b"provider-\xf4\x90\x80\x80",
        ):
            with self.subTest(row=row):
                result = run_check(row)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(result.stdout, b"")
                self.assertEqual(result.stderr, b"")


if __name__ == "__main__":
    unittest.main()
