"""Exercise the Redis persistence check with binary redis-cli replies."""

import io
import runpy
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

SKILL = Path(__file__).resolve().parents[1] / "devops" / "redis-admin"
SCRIPT = SKILL / "scripts" / "redis_persistence_dir.py"
CLI_STUB = """#!/usr/bin/env python3
import os
import sys

assert sys.argv[-4:] == ["--raw", "CONFIG", "GET", "dir"]
assert "--for-df" not in sys.argv
sys.stdout.buffer.write(bytes.fromhex(os.environ["REPLY"]))
sys.stderr.buffer.write(bytes.fromhex(os.environ["DIAGNOSTIC"]))
sys.exit(int(os.environ["STATUS"]))
"""


class RedisDirEncodingTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.bin = Path(temp.name)
        (self.bin / "python3").symlink_to(sys.executable)
        cli = self.bin / "redis-cli"
        cli.write_text(CLI_STUB, encoding="utf-8")
        cli.chmod(0o755)

    def run_check(
        self,
        reply: bytes,
        diagnostic: bytes = b"",
        status: int = 0,
        *,
        remote: bool = False,
        documented: bool = False,
        for_df: bool = False,
        extra_args: tuple = (),
        io_encoding: str = "utf-8",
        utf8_mode: bool = True,
    ) -> subprocess.CompletedProcess:
        command = [sys.executable, "-B", str(SCRIPT)]
        if for_df:
            command.append("--for-df")
        if documented:
            lines = (SKILL / "SKILL.md").read_text(encoding="utf-8").splitlines()
            (step,) = (
                line
                for line in lines
                if "redis_persistence_dir.py" in line and "df -h" in line
            )
            # NUL boundaries expose split arguments and repeated df calls.
            shell = 'df() { printf "%s\\0" df "$@"; }\n'
            shell += step.replace("<skill-dir>", shlex.quote(str(SKILL)))
            command = [shutil.which("bash") or "/bin/bash", "-c", shell]
        else:
            if remote:
                command.extend(["-h", "db.example"])
            command.extend(extra_args)
        return subprocess.run(
            command,
            env={
                "PATH": str(self.bin),
                "LC_ALL": "C",
                "PYTHONCOERCECLOCALE": "0",
                "PYTHONUTF8": "1" if utf8_mode else "0",
                "PYTHONIOENCODING": io_encoding,
                "PYTHONDONTWRITEBYTECODE": "1",
                "REPLY": reply.hex(),
                "DIAGNOSTIC": diagnostic.hex(),
                "STATUS": str(status),
            },
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    def test_invalid_byte_is_not_a_literal_replacement_character(self) -> None:
        literal = b"/data/\xef\xbf\xbd"
        valid = self.run_check(b"dir\n" + literal + b"\n")
        self.assertEqual(valid.returncode, 0, valid.stderr)
        self.assertEqual(valid.stdout, literal + b"\n")

        invalid = self.run_check(b"dir\n/data/\xff\n")
        self.assertEqual(invalid.returncode, 5, invalid.stdout)
        self.assertEqual(invalid.stdout, b"")
        self.assertIn(b"decode", invalid.stderr)

    def test_valid_paths_survive_line_endings_and_damaged_warnings(self) -> None:
        for path in (b"/data/ok", "/data/\u6570\u636e 1".encode("utf-8")):
            with self.subTest(path=path):
                result = self.run_check(b"dir\r\n" + path + b"\r\n\r\n", b"warn \xff\n")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, path + b"\n")
                self.assertEqual(result.stderr, b"")

    def test_display_mode_accepts_trailing_blank_rows_and_mixed_endings(self) -> None:
        cases = (
            (b"dir\n/data\n\n\n", b"/data\n"),
            (b"dir\r\n/data\r\n\r\n\r\n", b"/data\n"),
            (b"dir\r\n/data\n", b"/data\n"),
            (b"dir\n/data\n\r\n", b"/data\n"),
            (b"dir\n/data\n\r\r\n", b"/data\n"),
            (b"dir\r\r\n/data\r\r\n", b"/data\n"),
            (b"dir\n/data\r\n", b"/data\r\n"),
        )
        for reply, expected in cases:
            with self.subTest(reply=reply):
                result = self.run_check(reply)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, expected)

    def test_for_df_must_precede_connection_options(self) -> None:
        reply = b"dir\n/data/\xef\xbf\xbd\n"
        ok = self.run_check(reply, remote=True, for_df=True)
        self.assertEqual(ok.returncode, 6, ok.stderr)
        self.assertEqual(ok.stdout, b"/data/\xef\xbf\xbd\n")
        bad = self.run_check(reply, remote=True, extra_args=("--for-df",))
        self.assertEqual(bad.returncode, 64, bad.stderr)
        self.assertEqual(bad.stdout, b"")

    def test_invalid_bytes_anywhere_in_the_value_reject_the_whole_reply(self) -> None:
        for reply in (
            b"dir\n/data/\xe2\x82",
            b"dir\n/data/\xc3(\n",
            b"dir\n/data/ok\nmore\xff\n",
            b"DIR\r\n/data/sent auth \xff\r\n",
            b"dir\n./\xff\n",
        ):
            with self.subTest(reply=reply):
                result = self.run_check(reply)
                self.assertEqual(result.returncode, 5, result.stderr)
                self.assertEqual(result.stdout, b"")
                self.assertIn(b"decode", result.stderr)
                self.assertNotIn(b"Traceback", result.stderr)

    def test_damaged_diagnostics_keep_their_error_codes(self) -> None:
        cases = (
            (b"Warning \xff\nNOAUTH required\n", b"", 0, 3, b"REDISCLI_AUTH"),
            (b"NOPERM \xff\n", b"", 1, 4, b"INFO"),
            (b"warning \xff\n", b"ERR CONFIG disabled\n", 1, 4, b"INFO"),
            (b"dir\n/data/\xff\n", b"NOAUTH \xff\n", 1, 3, b"REDISCLI_AUTH"),
            (b"dir\n/data/\xff\n", b"lost connection \xff\n", 1, 5, b"lost connection"),
        )
        for reply, diagnostic, status, code, message in cases:
            with self.subTest(reply=reply, diagnostic=diagnostic):
                result = self.run_check(reply, diagnostic, status)
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertEqual(result.stdout, b"")
                self.assertIn(message, result.stderr)

    def test_remote_status_requires_a_usable_reply(self) -> None:
        valid = self.run_check(b"dir\n/data/\xef\xbf\xbd\n", remote=True)
        self.assertEqual(valid.returncode, 6, valid.stderr)
        self.assertEqual(valid.stdout, b"/data/\xef\xbf\xbd\n")
        self.assertIn(b"remote host", valid.stderr)
        invalid = self.run_check(b"dir\n/data/\xff\n", remote=True)
        self.assertEqual(invalid.returncode, 5, invalid.stderr)
        self.assertEqual(invalid.stdout, b"")

    def test_timeout_discards_partial_output(self) -> None:
        main = runpy.run_path(str(SCRIPT))["main"]
        timeout = subprocess.TimeoutExpired("redis-cli", 10, output=b"dir\n/data/\xff")
        out, err = io.StringIO(), io.StringIO()
        with patch("subprocess.run", side_effect=timeout):
            with redirect_stdout(out), redirect_stderr(err):
                self.assertEqual(main([]), 5)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("timed out after 10 seconds", err.getvalue())

    def test_pipe_encoding_cannot_change_df_or_remote_output(self) -> None:
        for encoding, path in (
            ("ascii:ignore", "/data/\ufffd"),
            ("ascii:replace", "/data/\u6570\u636e"),
            ("ascii:strict", "/data/\u6570\u636e \ufffd"),
            ("utf-8", "/data/a\u2028b\u2029c\u0085d"),
        ):
            with self.subTest(encoding=encoding):
                raw = path.encode("utf-8")
                reply = b"dir\n" + raw + b"\n"
                local = self.run_check(reply, documented=True, io_encoding=encoding)
                self.assertEqual(local.returncode, 0, local.stderr)
                self.assertEqual(local.stdout, b"df\0-h\0" + raw + b"\0")
                self.assertEqual(local.stderr, b"")

                remote = self.run_check(reply, remote=True, io_encoding=encoding)
                self.assertEqual(remote.returncode, 6, remote.stderr)
                self.assertEqual(remote.stdout, raw + b"\n")
                self.assertIn(b"remote host", remote.stderr)
                self.assertNotIn(b"Traceback", remote.stderr)

    def test_only_framing_is_removed_before_df(self) -> None:
        for eol, path in (
            (b"\n", b"/data/a\rb\rc\v\f\x1c\x1d\x1e\r"),
            (b"\r\n", b"/data/a\rb\r "),
        ):
            with self.subTest(eol=eol):
                result = self.run_check(b"DIR" + eol + path + eol, documented=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, b"df\0-h\0" + path + b"\0")

    def test_for_df_rejects_embedded_lf_and_extra_rows(self) -> None:
        for reply in (
            b"dir\n/data/end\n\r\n",
            b"dir\n/data/end\n/data/other\n",
            b"dir\n/data/end\n\n\n",
            b"dir\r\n/data/a\nb\r\n",
            b"dir\n/data/a\nb\n",
        ):
            with self.subTest(reply=reply):
                result = self.run_check(reply, documented=True)
                self.assertEqual(result.returncode, 5, result.stderr)
                self.assertEqual(result.stdout, b"")
                self.assertNotIn(b"Traceback", result.stderr)

    def test_shell_unsafe_paths_never_reach_df(self) -> None:
        for reply in (
            b"dir\n/data/a\x00b\n",
            b"dir\n/data/partial",
            b"dir\n/data/end\n\n",
            b"dir\r\n/data/end\n\r\n",
            b"dir\r\n/data/end\r\n\r\n",
            b"dir\xe2\x80\xa8/data/fake-key\n",
        ):
            with self.subTest(reply=reply):
                result = self.run_check(
                    reply, documented=True, io_encoding="ascii:strict"
                )
                self.assertEqual(result.returncode, 5, result.stderr)
                self.assertEqual(result.stdout, b"")
                self.assertTrue(result.stderr)
                self.assertNotIn(b"Traceback", result.stderr)

        remote = self.run_check(b"dir\n/data/a\x00b\n", remote=True)
        self.assertEqual(remote.returncode, 5, remote.stderr)
        self.assertEqual(remote.stdout, b"")

    def test_c_locale_without_python_utf8_mode(self) -> None:
        for path, code, expected in (
            (b"/data/a b", 0, b"df\0-h\0/data/a b\0"),
            (b"/data/\xff", 5, b""),
        ):
            with self.subTest(path=path):
                result = self.run_check(
                    b"dir\n" + path + b"\n",
                    documented=True,
                    io_encoding="ascii:ignore",
                    utf8_mode=False,
                )
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertEqual(result.stdout, expected)

    def test_filesystem_encoding_is_independent_of_stdout(self) -> None:
        main = runpy.run_path(str(SCRIPT))["main"]
        # macOS uses UTF-8 even in the C locale.
        for encoding, path, code in (
            ("latin-1", b"/data/\xe9", 0),
            ("ascii", b"/data/\xc3\xa9", 5),
        ):
            with self.subTest(encoding=encoding):
                reply = subprocess.CompletedProcess([], 0, b"dir\n" + path + b"\n", b"")
                out = io.TextIOWrapper(io.BytesIO(), encoding="ascii", errors="ignore")
                err = io.StringIO()
                with patch("sys.getfilesystemencoding", return_value=encoding), patch(
                    "subprocess.run", return_value=reply
                ):
                    with redirect_stdout(out), redirect_stderr(err):
                        self.assertEqual(main(["--for-df"]), code, err.getvalue())
                out.flush()
                expected = path + b"\n" if code == 0 else b""
                self.assertEqual(out.buffer.getvalue(), expected)

    def test_documented_step_skips_df_on_failure(self) -> None:
        for reply, diagnostic, status, code in (
            (b"dir\n/data/\xff\n", b"", 0, 5),
            (b"dir\n/data/ok\n", b"connection lost \xff\n", 1, 5),
            (b"dir\n/data/ok\n", b"NOPERM \xff\n", 1, 4),
            (b"NOAUTH \xff\n", b"", 0, 3),
            (b"dir\n./data\n", b"", 0, 2),
        ):
            with self.subTest(reply=reply, diagnostic=diagnostic):
                result = self.run_check(reply, diagnostic, status, documented=True)
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertEqual(result.stdout, b"")


if __name__ == "__main__":
    unittest.main()
