#!/usr/bin/env python3
"""Regression tests for Unicode and control-character validation in get-metadata.sh."""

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


def prepare_fake_curl(root: Path, token_output: bytes = b"test-token") -> tuple[Path, Path]:
    bindir = root / "bin"
    bindir.mkdir()
    log = root / "curl.argv"
    token_file = root / "token.out"
    token_file.write_bytes(token_output)
    curl = bindir / "curl"
    curl.write_text(
        "#!/bin/sh\n"
        'printf "%s\\037" "$@" >> "$CURL_ARGV_LOG"\n'
        'printf "\\n" >> "$CURL_ARGV_LOG"\n'
        'case "$*" in\n'
        '  *"/token"*) cat "$TOKEN_FILE" ;;\n'
        "  *) printf 'i-123456' ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    curl.chmod(0o755)
    return bindir, log


def curl_calls(log: Path) -> list[list[str]]:
    if not log.exists():
        return []
    calls = []
    for line in log.read_text(encoding="utf-8").splitlines():
        if line.endswith("\x1f"):
            line = line[:-1]
        calls.append(line.split("\x1f"))
    return calls


class MetadataUnicodeValidationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bash = shutil.which("bash")
        if not cls.bash:
            raise unittest.SkipTest("bash not available")

    def _run(
        self,
        root: Path,
        *args: str,
        token_output: bytes = b"test-token",
        extra_env: dict[str, str] | None = None,
    ) -> tuple[subprocess.CompletedProcess[str], list[list[str]]]:
        bindir, log = prepare_fake_curl(root, token_output)
        env = {
            "PATH": f"{bindir}:/usr/bin:/bin",
            "HOME": str(root),
            "CURL_ARGV_LOG": str(log),
            "TOKEN_FILE": str(root / "token.out"),
            "LC_ALL": "C",
            "TERM": "dumb",
        }
        if extra_env:
            env.update(extra_env)
        proc = subprocess.run(
            [self.bash, str(SCRIPT), *args],
            cwd=root,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        return proc, curl_calls(log)

    def test_rejects_c1_and_unicode_spaces_in_path_before_curl(self) -> None:
        paths = (
            "instance\x7fid",
            "instance\u0080id",
            "instance\u0085id",
            "instance\u00a0id",
            "instance\u1680id",
            "instance\u2000id",
            "instance\u200aid",
            "instance\u2028id",
            "instance\u2029id",
            "instance\u202fid",
            "instance\u205fid",
            "instance\u3000id",
        )
        for path in paths:
            with self.subTest(path=path), tempfile.TemporaryDirectory() as tmp:
                proc, calls = self._run(Path(tmp), path)
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertIn("Invalid metadata path", proc.stderr)
                self.assertEqual(proc.stdout, "")
                self.assertEqual(calls, [])

    def test_rejects_c1_and_unicode_spaces_in_urls_before_curl(self) -> None:
        for base in (
            "http://127.0.0.1/meta\u0080",
            "http://127.0.0.1/meta\u00a0",
            "http://127.0.0.1/meta\u2028",
            "http://127.0.0.1/meta\u3000",
        ):
            with self.subTest(base=base), tempfile.TemporaryDirectory() as tmp:
                proc, calls = self._run(Path(tmp), "instance-id", extra_env={"METADATA_BASE": base})
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertIn("Invalid METADATA_BASE", proc.stderr)
                self.assertEqual(calls, [])

        for url in (
            "http://127.0.0.1/token\u0080",
            "http://127.0.0.1/token\u00a0",
            "http://127.0.0.1/token\u2028",
        ):
            with self.subTest(url=url), tempfile.TemporaryDirectory() as tmp:
                proc, calls = self._run(
                    Path(tmp), "--v2", "instance-id", extra_env={"TOKEN_URL": url}
                )
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertIn("Invalid TOKEN_URL", proc.stderr)
                self.assertEqual(calls, [])

    def test_rejects_invalid_unicode_in_token_response(self) -> None:
        tokens = (
            "tok\u0080en".encode("utf-8"),
            "tok\u00a0en".encode("utf-8"),
            "tok\u2028en".encode("utf-8"),
        )
        for token in tokens:
            with self.subTest(token=token), tempfile.TemporaryDirectory() as tmp:
                proc, calls = self._run(
                    Path(tmp), "--v2", "instance-id", token_output=token
                )
                self.assertEqual(proc.returncode, 1, proc.stderr)
                self.assertIn("Failed to obtain valid IMDSv2 token", proc.stderr)
                self.assertEqual(proc.stdout, "")
                self.assertEqual(len(calls), 1)
                self.assertIn("X-aliyun-ecs-metadata-token-ttl-seconds: 21600", calls[0])

    @unittest.skipIf(os.name == "nt", "raw argv/env bytes are POSIX-only")
    def test_rejects_invalid_utf8_bytes_before_curl(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bindir, log = prepare_fake_curl(root)
            env = {
                b"PATH": os.fsencode(bindir) + b":/usr/bin:/bin",
                b"HOME": os.fsencode(root),
                b"CURL_ARGV_LOG": os.fsencode(log),
                b"TOKEN_FILE": os.fsencode(root / "token.out"),
                b"LC_ALL": b"C",
                b"TERM": b"dumb",
            }
            proc = subprocess.run(
                [os.fsencode(self.bash), os.fsencode(SCRIPT), b"instance\x80id"],
                cwd=root,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 2, proc.stderr)
            self.assertIn(b"Invalid metadata path", proc.stderr)
            self.assertEqual(curl_calls(log), [])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bindir, log = prepare_fake_curl(root)
            env = {
                b"PATH": os.fsencode(bindir) + b":/usr/bin:/bin",
                b"HOME": os.fsencode(root),
                b"CURL_ARGV_LOG": os.fsencode(log),
                b"TOKEN_FILE": os.fsencode(root / "token.out"),
                b"LC_ALL": b"C",
                b"TERM": b"dumb",
                b"METADATA_BASE": b"http://127.0.0.1/meta\x80",
            }
            proc = subprocess.run(
                [os.fsencode(self.bash), os.fsencode(SCRIPT), b"instance-id"],
                cwd=root,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 2, proc.stderr)
            self.assertIn(b"Invalid METADATA_BASE", proc.stderr)
            self.assertEqual(curl_calls(log), [])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bindir, log = prepare_fake_curl(root)
            env = {
                b"PATH": os.fsencode(bindir) + b":/usr/bin:/bin",
                b"HOME": os.fsencode(root),
                b"CURL_ARGV_LOG": os.fsencode(log),
                b"TOKEN_FILE": os.fsencode(root / "token.out"),
                b"LC_ALL": b"C",
                b"TERM": b"dumb",
                b"TOKEN_URL": b"http://127.0.0.1/token\x80",
            }
            proc = subprocess.run(
                [os.fsencode(self.bash), os.fsencode(SCRIPT), b"--v2", b"instance-id"],
                cwd=root,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 2, proc.stderr)
            self.assertIn(b"Invalid TOKEN_URL", proc.stderr)
            self.assertEqual(curl_calls(log), [])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bindir, log = prepare_fake_curl(root, token_output=b"tok\x80en")
            env = {
                b"PATH": os.fsencode(bindir) + b":/usr/bin:/bin",
                b"HOME": os.fsencode(root),
                b"CURL_ARGV_LOG": os.fsencode(log),
                b"TOKEN_FILE": os.fsencode(root / "token.out"),
                b"LC_ALL": b"C",
                b"TERM": b"dumb",
            }
            proc = subprocess.run(
                [os.fsencode(self.bash), os.fsencode(SCRIPT), b"--v2", b"instance-id"],
                cwd=root,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 1, proc.stderr)
            self.assertIn(b"Failed to obtain valid IMDSv2 token", proc.stderr)
            self.assertEqual(len(curl_calls(log)), 1)

    def test_valid_non_ascii_path_still_fetches(self) -> None:
        for path in ("实例-id", "अ-id", "한-id", "😀-id", "\U0010ffff-id"):
            with self.subTest(path=path), tempfile.TemporaryDirectory() as tmp:
                proc, calls = self._run(Path(tmp), path)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout.strip(), "i-123456")
                self.assertEqual(len(calls), 1)
                self.assertTrue(calls[0][-1].endswith("/" + path))


if __name__ == "__main__":
    unittest.main()
