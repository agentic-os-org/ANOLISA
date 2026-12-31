"""Exercise the MySQL datadir helper client contract without a live server."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1] / "devops" / "mysql-admin"


def run_bash(code, *args, data=b"", **overrides):
    # Resolve Bash explicitly on Windows so CreateProcess doesn't pick wsl.exe.
    bash = shutil.which("bash")
    if not bash:
        raise unittest.SkipTest("Bash required for shell helpers")
    return subprocess.run(
        [bash, "--noprofile", "--norc", "-c", code, "bash", *args],
        input=data, capture_output=True, cwd=ROOT, timeout=20,
        env={**os.environ, **overrides},
    )


def mysql(work, reply, *args, client="cat", lastpipe=False, strict=False):
    stub = work / "mysql"
    stub.write_bytes(("#!/usr/bin/env bash\n" + client + "\n").encode())
    stub.chmod(0o755)
    code = 'PATH="$1:$PATH"; shift; '
    if lastpipe:
        code += "shopt -s lastpipe; "
    if strict:
        code += "set -euo pipefail; shopt -s inherit_errexit 2>/dev/null || :; "
    return run_bash(code + 'source scripts/mysql_datadir.sh', str(work), *args, data=reply)


class MysqlDatadirClientContractTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.work = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_defaults_first_and_raw_path_preserved(self):
        option = "--defaults-extra-file=dir with spaces/a'$*\\b.cnf"
        client = r"""
[[ $# == 8 && $1 == "--defaults-extra-file=dir with spaces/a'\$*\\b.cnf" &&
   $2 == --batch && $3 == --skip-vertical && $4 == --skip-auto-vertical-output &&
   $5 == --raw && $6 == -N && $7 == -e &&
   $8 == 'SELECT @@datadir;' ]] || exit 9
cat"""
        path = "/dir with spaces/数据/$*'\\n\t ".encode()
        result = mysql(self.work, path + b"\r\n", option, client=client)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, path + b"\n")

    def test_vertical_client_defaults_do_not_corrupt_datadir(self):
        client = r"""
for arg in "$@"; do
    [[ $arg == --skip-vertical ]] && skip_vertical=1
    [[ $arg == --skip-auto-vertical-output ]] && skip_auto_vertical=1
done
if [[ ${skip_vertical:-0} == 1 && ${skip_auto_vertical:-0} == 1 ]]; then
    printf '/srv/db\n'
else
    printf '*************************** 1. row ***************************\n'
    printf '       @@datadir: /srv/db\n'
fi"""
        result = mysql(self.work, b"", client=client)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"/srv/db\n")

    def test_usage(self):
        for args in (["--defaults-extra-file="], ["--defaults-extra-file", "file"],
                     ["--defaults-file=x"], ["--defaults-extra-file=x", "extra"]):
            with self.subTest(args=args):
                result = mysql(self.work, b"/unused\n", *args, client="exit 9")
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(result.stdout, b"")
                self.assertIn(b"usage", result.stderr)

    def test_rejects_malformed_rows(self):
        for reply in (b"", b"relative\n", b"/p\n\n", b"/p\n/q\n", b"/p\r",
                      b"/a\0b\n", b"/a\n\0", b"/p\x1b\n", b"/p\xff\n", b"/p\xc2\x80\n"):
            with self.subTest(reply=reply):
                result = mysql(self.work, reply)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(result.stdout, b"")
                self.assertIn(b"expected", result.stderr)

    def test_nul_does_not_mask_client_status(self):
        for lastpipe in (False, True):
            for status in (0, 7):
                with self.subTest(lastpipe=lastpipe, status=status):
                    result = mysql(self.work, b"/path\0" + b"x" * 100000 + b"\n",
                                   client=f"cat; exit {status}", lastpipe=lastpipe)
                    self.assertEqual(result.returncode, status or 1, result.stderr)
                    self.assertEqual(result.stdout, b"")
                    expected = b"mysql exit 7" if status else b"expected"
                    self.assertIn(expected, result.stderr)

    def test_stalled_client_never_publishes_partial_output(self):
        if run_bash("[[ $(timeout --help 2>/dev/null) == *-k* ]]").returncode:
            self.skipTest("Stall protection requires timeout with kill-after support")
        result = mysql(self.work, b"", client=r"printf '/partial\n'; exec sleep 11", strict=True)
        self.assertEqual(result.returncode, 124, result.stderr)
        self.assertIn(b"timed out", result.stderr)
        self.assertEqual(result.stdout, b"")

    def test_strict_without_usable_timeout(self):
        for incompatible in (False, True):
            for status in (0, 7, 124):
                with self.subTest(incompatible=incompatible, status=status):
                    client = self.work / "mysql"
                    client.write_bytes((
                        "#!/bin/bash\n"
                        "[[ $1 == '--defaults-extra-file=a b' && $2 == --batch ]] || exit 9\n"
                        "printf '/data dir\\n'\n"
                        f"exit {status}\n"
                    ).encode())
                    client.chmod(0o755)
                    if incompatible:
                        other = self.work / "timeout"
                        other.write_bytes(b"#!/bin/bash\nexit 125\n")
                        other.chmod(0o755)
                    result = run_bash(
                        'set -euo pipefail; PATH="$1"; shift; source scripts/mysql_datadir.sh',
                        str(self.work), "--defaults-extra-file=a b",
                    )
                    self.assertEqual(result.returncode, status, result.stderr)
                    self.assertEqual(result.stdout, b"" if status else b"/data dir\n")
                    if status:
                        self.assertIn(f"mysql exit {status}".encode(), result.stderr)
                    else:
                        self.assertEqual(result.stderr, b"")

    def test_strict_shell_function(self):
        result = run_bash(
            r"""set -euo pipefail; mysql() { printf '/dir\n'; }; source scripts/mysql_datadir.sh"""
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"/dir\n")
        self.assertEqual(result.stderr, b"")

    def test_strict_executable(self):
        for reply, status, expected in ((b"/data\n", 0, 0), (b"/data\0suffix\n", 0, 1),
                                        (b"/data\n", 7, 7)):
            with self.subTest(reply=reply, status=status):
                result = mysql(self.work, reply, client=f"cat; exit {status}",
                               lastpipe=True, strict=True)
                self.assertEqual(result.returncode, expected, result.stderr)
                self.assertEqual(result.stdout, b"" if expected else b"/data\n")
                self.assertEqual(bool(result.stderr), bool(expected))

    def test_complete_row_still_requires_client_success(self):
        for status in (0, 7, 42):
            with self.subTest(status=status):
                result = mysql(self.work, b"/data/.\n", client=f"cat; exit {status}",
                               lastpipe=True)
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertEqual(result.stdout, b"" if status else b"/data/.\n")
                if status:
                    self.assertIn(b"mysql exit", result.stderr)

    def test_shell_function_exec_or_exit_cannot_bypass_nul_sentinel(self):
        cases = (
            ("exec_embedded_nul", r"""mysql() { exec "$(type -P printf)" '/srv/db\0wrong\n'; }""", 1, b"", b"expected"),
            ("exit_embedded_nul", r"""mysql() { printf '/srv/db\0wrong\n'; exit 0; }""", 1, b"", b"expected"),
            ("exit_trailing_nul", r"""mysql() { printf '/srv/db\0'; exit 0; }""", 1, b"", b"expected"),
            ("exec_valid_path", r"""mysql() { exec "$(type -P printf)" '/srv/db\n'; }""", 0, b"/srv/db\n", b""),
            ("exit_nonzero_status", r"""mysql() { printf '/srv/db\n'; exit 7; }""", 7, b"", b"mysql exit 7"),
        )
        for name, fn_def, expected_rc, expected_out, expected_err in cases:
            for strict in (False, True):
                with self.subTest(case=name, strict=strict):
                    prefix = "set -euo pipefail; shopt -s lastpipe; " if strict else ""
                    result = run_bash(f"{prefix}{fn_def}; source scripts/mysql_datadir.sh")
                    self.assertEqual(result.returncode, expected_rc, result.stderr)
                    self.assertEqual(result.stdout, expected_out)
                    if expected_err:
                        self.assertIn(expected_err, result.stderr)
                    else:
                        self.assertEqual(result.stderr, b"")
