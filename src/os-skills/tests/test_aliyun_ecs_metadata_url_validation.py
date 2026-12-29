#!/usr/bin/env python3
"""Regression tests for get-metadata.sh URL validation and curl argv safety."""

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
BASH = shutil.which("bash")


@unittest.skipUnless(BASH, "requires bash")
class MetadataUrlValidationTests(unittest.TestCase):
    def _run(
        self,
        root: Path,
        *args: str,
        extra_env: dict[str, str] | None = None,
    ) -> tuple[subprocess.CompletedProcess[str], list[list[str]], Path]:
        bindir = root / "bin"
        bindir.mkdir()
        argv_log = root / "curl.argv"
        marker = root / "curl.called"
        curl = bindir / "curl"
        curl.write_text(
            "#!/bin/sh\n"
            'printf "%s\\037" "$@" >> "$CURL_ARGV_LOG"\n'
            'printf "\\n" >> "$CURL_ARGV_LOG"\n'
            f'printf "called\\n" > "{marker}"\n'
            'case "$*" in\n'
            '  *"/token"*) printf "test-token" ;;\n'
            '  *) printf "i-123456" ;;\n'
            "esac\n",
            encoding="utf-8",
        )
        curl.chmod(0o755)
        env = {
            "PATH": f"{bindir}:/usr/bin:/bin",
            "HOME": str(root),
            "LC_ALL": "C",
            "TERM": "dumb",
            "CURL_ARGV_LOG": str(argv_log),
        }
        if extra_env:
            env.update(extra_env)
        proc = subprocess.run(
            [BASH, str(SCRIPT), *args],
            cwd=root,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=15,
        )
        calls = []
        if argv_log.exists():
            for line in argv_log.read_text(encoding="utf-8").splitlines():
                if line.endswith("\x1f"):
                    line = line[:-1]
                calls.append(line.split("\x1f"))
        return proc, calls, marker

    def test_option_like_metadata_base_is_rejected_before_curl(self) -> None:
        for base in ("--url=file:///etc", "-o/tmp/out", "--config=/tmp/curl.cfg"):
            with self.subTest(base=base), tempfile.TemporaryDirectory() as tmp:
                proc, calls, marker = self._run(
                    Path(tmp),
                    "passwd",
                    extra_env={"METADATA_BASE": base},
                )
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertEqual(proc.stdout, "")
                self.assertIn("Invalid METADATA_BASE", proc.stderr)
                self.assertEqual(calls, [])
                self.assertFalse(marker.exists(), "curl must not run for invalid METADATA_BASE")

    def test_invalid_metadata_base_urls_are_rejected_before_curl(self) -> None:
        invalid = (
            "file:///etc",
            "ftp://127.0.0.1/meta",
            "http://",
            "http:///meta",
            "http://127.0.0.1/meta\n",
            "http://127.0.0.1/meta ",
            "http://127.0.0.1/meta\\evil",
            "http://127.0.0.1/meta?x=1",
            "http://127.0.0.1/meta#frag",
        )
        for base in invalid:
            with self.subTest(base=base), tempfile.TemporaryDirectory() as tmp:
                proc, calls, marker = self._run(
                    Path(tmp),
                    "instance-id",
                    extra_env={"METADATA_BASE": base},
                )
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertEqual(proc.stdout, "")
                self.assertIn("Invalid METADATA_BASE", proc.stderr)
                self.assertEqual(calls, [])
                self.assertFalse(marker.exists())

    def test_invalid_token_urls_are_rejected_in_v2_before_curl(self) -> None:
        invalid = (
            "ftp://127.0.0.1/token",
            "--url=file:///etc",
            "http://",
            "http://127.0.0.1/token\n",
            "http://127.0.0.1/token ",
        )
        for url in invalid:
            with self.subTest(url=url), tempfile.TemporaryDirectory() as tmp:
                proc, calls, marker = self._run(
                    Path(tmp),
                    "--v2",
                    "instance-id",
                    extra_env={"TOKEN_URL": url},
                )
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertEqual(proc.stdout, "")
                self.assertIn("Invalid TOKEN_URL", proc.stderr)
                self.assertEqual(calls, [])
                self.assertFalse(marker.exists())

    def test_v1_still_ignores_unused_invalid_token_url(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc, calls, _ = self._run(
                Path(tmp),
                "instance-id",
                extra_env={"TOKEN_URL": "ftp://127.0.0.1/token"},
            )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][-1], "http://100.100.100.200/latest/meta-data/instance-id")

    def test_urls_are_passed_after_end_of_options_marker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc, calls, _ = self._run(
                Path(tmp),
                "instance-id",
                extra_env={
                    "METADATA_BASE": "http://127.0.0.1:8080/meta[1-2]/",
                },
            )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][-2], "--")
        self.assertEqual(calls[0][-1], "http://127.0.0.1:8080/meta[1-2]/instance-id")
        self.assertIn("-g", calls[0])

        with tempfile.TemporaryDirectory() as tmp:
            proc, calls, _ = self._run(
                Path(tmp),
                "--v2",
                "instance-id",
                extra_env={
                    "METADATA_BASE": "HTTPS://127.0.0.1:8443/meta",
                    "TOKEN_URL": "http://127.0.0.1:8080/token",
                },
            )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][-2:], ["--", "http://127.0.0.1:8080/token"])
        self.assertIn("X-aliyun-ecs-metadata-token-ttl-seconds: 21600", calls[0])
        self.assertEqual(
            calls[1][-2:],
            ["--", "HTTPS://127.0.0.1:8443/meta/instance-id"],
        )
        self.assertIn("X-aliyun-ecs-metadata-token: test-token", calls[1])


if __name__ == "__main__":
    unittest.main()
