#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for NUL-byte rejection in get-metadata.sh IMDSv2 tokens."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "aliyun"
    / "aliyun-ecs"
    / "scripts"
    / "get-metadata.sh"
)


def _prepare_curl_stub(
    root: Path, token_output: bytes, token_rc: int = 0
) -> tuple[Path, Path, Path]:
    bindir = root / "bin"
    bindir.mkdir(exist_ok=True)
    log = root / "curl.argv"
    log.unlink(missing_ok=True)
    token_file = root / "token.bin"
    token_file.write_bytes(token_output)
    curl = bindir / "curl"
    curl.write_text(
        "#!/bin/sh\n"
        'printf "%s\\037" "$@" >> "$CURL_ARGV_LOG"\n'
        'printf "\\n" >> "$CURL_ARGV_LOG"\n'
        'case "$*" in\n'
        '  *"/latest/api/token"*)\n'
        '    cat "$TOKEN_FILE"\n'
        '    exit "$TOKEN_RC"\n'
        "    ;;\n"
        "  *)\n"
        '    printf "i-123456"\n'
        "    ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    curl.chmod(0o755)
    return bindir, log, token_file


def _read_argv_calls(log: Path) -> list[list[str]]:
    if not log.exists():
        return []
    calls = []
    for line in log.read_text(encoding="utf-8").splitlines():
        if line.endswith("\x1f"):
            line = line[:-1]
        calls.append(line.split("\x1f"))
    return calls


class MetadataNulTokenTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not SCRIPT.is_file():
            raise unittest.SkipTest(f"missing script: {SCRIPT}")
        cls.bash = shutil.which("bash")
        if not cls.bash:
            raise unittest.SkipTest("bash not available")

    def _run_stub(
        self,
        root: Path,
        *args: str,
        token_output: bytes,
        token_rc: int = 0,
    ) -> tuple[subprocess.CompletedProcess[str], list[list[str]]]:
        bindir, log, token_file = _prepare_curl_stub(root, token_output, token_rc=token_rc)
        path_prefix = str(bindir)
        env = {
            "PATH": path_prefix + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(root),
            "CURL_ARGV_LOG": str(log),
            "TOKEN_FILE": str(token_file),
            "TOKEN_RC": str(token_rc),
            "LC_ALL": "C",
            "TERM": "dumb",
        }
        proc = subprocess.run(
            [self.bash, "--noprofile", "--norc", str(SCRIPT), *args],
            cwd=str(root),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        return proc, _read_argv_calls(log)

    def test_rejects_embedded_leading_trailing_and_only_nul_tokens(self) -> None:
        bad_tokens = (
            b"tok\x00en",
            b"\x00test-token",
            b"test-token\x00",
            b"test-token\x00\n",
            b"test-token\x00\r\n",
            b"\x00",
            b"\x00\x00",
        )
        for token_output in bad_tokens:
            with self.subTest(token=token_output), tempfile.TemporaryDirectory() as tmp:
                proc, calls = self._run_stub(
                    Path(tmp).resolve(), "--v2", "instance-id", token_output=token_output
                )
                self.assertEqual(proc.returncode, 1, proc.stderr)
                self.assertEqual(proc.stdout, "")
                self.assertIn("Failed to obtain valid IMDSv2 token", proc.stderr)
                self.assertEqual(len(calls), 1, calls)
                self.assertIn("http://100.100.100.200/latest/api/token", calls[0])

    def test_large_nul_payload_with_curl_failure_exits_1_cleanly(self) -> None:
        payload = b"tok\x00" + b"x" * 100000
        with tempfile.TemporaryDirectory() as tmp:
            proc, calls = self._run_stub(
                Path(tmp).resolve(),
                "--v2",
                "instance-id",
                token_output=payload,
                token_rc=7,
            )
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertIn("Failed to obtain valid IMDSv2 token", proc.stderr)
        self.assertEqual(len(calls), 1, calls)

    def test_valid_tokens_still_succeed(self) -> None:
        for token_output, expected in (
            (b"test-token", "test-token"),
            (b"test-token\n", "test-token"),
            (b"test-token\r\n", "test-token"),
            (b"test-token\r", "test-token"),
            (b"test-token.\n", "test-token."),
        ):
            with self.subTest(token=token_output), tempfile.TemporaryDirectory() as tmp:
                proc, calls = self._run_stub(
                    Path(tmp).resolve(), "--v2", "instance-id", token_output=token_output
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout.strip(), "i-123456")
                self.assertEqual(len(calls), 2, calls)
                self.assertIn(f"X-aliyun-ecs-metadata-token: {expected}", calls[1])

    @unittest.skipUnless(os.name == "posix", "requires POSIX shell-function harness")
    def test_shell_function_curl_exec_or_exit_still_rejects_nul_with_lastpipe(self) -> None:
        payload = b"tok\x00en\n"
        fn_cases = (
            (
                "exec_fn",
                'curl() { printf "call\\n" >> "$CALL_LOG"; exec "$(type -P cat)" "$TOKEN_FILE"; }',
            ),
            (
                "exit_fn",
                'curl() { printf "call\\n" >> "$CALL_LOG"; cat "$TOKEN_FILE"; exit 0; }',
            ),
        )
        for name, fn_def in fn_cases:
            for lastpipe in (False, True):
                with self.subTest(case=name, lastpipe=lastpipe), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp).resolve()
                    token_file = root / "token.bin"
                    token_file.write_bytes(payload)
                    call_log = root / "calls.log"
                    prefix = "shopt -s lastpipe; " if lastpipe else ""
                    code = (
                        f'{prefix}{fn_def}; '
                        f'run_script() {{ set -- "$@"; source "{SCRIPT}"; }}; '
                        f'run_script "$@"'
                    )
                    env = {
                        **os.environ,
                        "TOKEN_FILE": str(token_file),
                        "CALL_LOG": str(call_log),
                        "LC_ALL": "C",
                        "TERM": "dumb",
                    }
                    proc = subprocess.run(
                        [self.bash, "--noprofile", "--norc", "-c", code, "bash", "--v2", "instance-id"],
                        cwd=str(root),
                        env=env,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        encoding="utf-8",
                        errors="replace",
                        timeout=30,
                    )
                    calls = call_log.read_text(encoding="utf-8").splitlines() if call_log.exists() else []
                    self.assertEqual(proc.returncode, 1, proc.stderr)
                    self.assertEqual(proc.stdout, "")
                    self.assertIn("Failed to obtain valid IMDSv2 token", proc.stderr)
                    self.assertEqual(len(calls), 1, calls)


if __name__ == "__main__":
    unittest.main()
