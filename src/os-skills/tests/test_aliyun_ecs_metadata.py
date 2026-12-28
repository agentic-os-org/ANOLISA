#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for the aliyun-ecs metadata helper."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "aliyun"
    / "aliyun-ecs"
    / "scripts"
    / "get-metadata.sh"
)
SKILL_DIR = SCRIPT.parents[1]
SCRIPT_REL = SCRIPT.relative_to(REPO_ROOT).as_posix()


def prepare_fake_curl(root: Path) -> tuple[Path, Path]:
    bindir = root / "bin"
    bindir.mkdir(exist_ok=True)
    log = root / "curl.log"
    log.unlink(missing_ok=True)
    curl = bindir / "curl"
    curl.write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "$*" >> "$CURL_LOG"\n'
        'case "$*" in\n'
        '  *"/latest/api/token"*) printf "test-token" ;;\n'
        '  *) printf "i-123456" ;;\n'
        "esac\n",
        encoding="utf-8",
    )
    curl.chmod(0o755)
    return bindir, log


def run_metadata(root: Path, bash: str, *args: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    bindir, log = prepare_fake_curl(root)
    env = {
        "PATH": str(bindir),
        "HOME": str(root),
        "CURL_LOG": str(log),
        "LC_ALL": "C",
        "TERM": "dumb",
    }
    proc = subprocess.run(
        [bash, str(SCRIPT), *args],
        cwd=str(root),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=30,
    )
    calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return proc, calls


def run_metadata_direct(root: Path, bash: str, *args: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    bindir, log = prepare_fake_curl(root)
    env = {
        "PATH": str(bindir),
        "HOME": str(root),
        "CURL_LOG": str(log),
        "LC_ALL": "C",
        "TERM": "dumb",
    }
    if os.name == "posix":
        env["PATH"] = str(bindir) + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin")
        command = ["./scripts/get-metadata.sh", *args]
        cwd = str(SKILL_DIR)
    else:
        command = [bash, str(SCRIPT), *args]
        cwd = str(root)
    proc = subprocess.run(
        command,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=30,
    )
    calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return proc, calls


class TestAliyunEcsMetadata(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not SCRIPT.is_file():
            raise unittest.SkipTest(f"missing script: {SCRIPT}")
        cls.bash = shutil.which("bash")
        if not cls.bash:
            raise unittest.SkipTest("bash not available")

    def test_v1_fetches_metadata_without_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc, calls = run_metadata(Path(tmp).resolve(), self.bash, "instance-id")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "i-123456")
        self.assertEqual(len(calls), 1)
        self.assertIn("http://100.100.100.200/latest/meta-data/instance-id", calls[0])
        self.assertNotIn("X-aliyun-ecs-metadata-token", calls[0])

    def test_v2_requests_token_then_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc, calls = run_metadata(Path(tmp).resolve(), self.bash, "--v2", "instance-id")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "i-123456")
        self.assertEqual(len(calls), 2)
        self.assertIn("PUT", calls[0])
        self.assertIn("http://100.100.100.200/latest/api/token", calls[0])
        self.assertIn("X-aliyun-ecs-metadata-token-ttl-seconds: 21600", calls[0])
        self.assertIn("X-aliyun-ecs-metadata-token: test-token", calls[1])
        self.assertIn("http://100.100.100.200/latest/meta-data/instance-id", calls[1])

    def test_documented_direct_invocation(self) -> None:
        cases = ((("instance-id",), 1), (("--v2", "instance-id"), 2))
        for args, expected_calls in cases:
            with self.subTest(args=args), tempfile.TemporaryDirectory() as tmp:
                proc, calls = run_metadata_direct(Path(tmp).resolve(), self.bash, *args)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout.strip(), "i-123456")
                self.assertEqual(len(calls), expected_calls)
                self.assertIn("http://100.100.100.200/latest/meta-data/instance-id", calls[-1])

    def test_script_is_executable(self) -> None:
        if os.name == "posix":
            self.assertTrue(SCRIPT.stat().st_mode & 0o111, f"{SCRIPT} lacks executable bit")
            self.assertTrue(os.access(SCRIPT, os.X_OK), f"{SCRIPT} is not executable")
        git = shutil.which("git")
        if not git or not (REPO_ROOT / ".git").exists():
            self.skipTest("git checkout not available")
        proc = subprocess.run(
            [git, "-C", str(REPO_ROOT), "ls-files", "-s", "--", SCRIPT_REL],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(proc.stdout.startswith("100755 "), proc.stdout)

    def test_rejects_leading_slash_and_parent_segments(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for path in ("/instance-id", "../instance-id", "network/../../instance-id"):
                proc, calls = run_metadata(root, self.bash, path)
                self.assertEqual(proc.returncode, 2, path)
                self.assertIn("Invalid metadata path", proc.stderr)
                self.assertEqual(calls, [])

    def test_rejects_unknown_option_and_missing_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proc, calls = run_metadata(root, self.bash, "--bogus", "instance-id")
            self.assertEqual(proc.returncode, 2)
            self.assertIn("Unknown option", proc.stderr)
            self.assertEqual(calls, [])
            proc, calls = run_metadata(root, self.bash)
            self.assertEqual(proc.returncode, 2)
            self.assertIn("Usage:", proc.stderr)
            self.assertEqual(calls, [])

    def test_rejects_extra_arguments(self) -> None:
        cases = (
            ("instance-id", "extra"),
            ("instance-id", "--v2"),
            ("--v2", "instance-id", "extra"),
            ("--", "instance-id", "extra"),
        )
        for args in cases:
            with self.subTest(args=args), tempfile.TemporaryDirectory() as tmp:
                proc, calls = run_metadata(Path(tmp).resolve(), self.bash, *args)
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertIn("Unexpected argument", proc.stderr)
                self.assertIn("Usage:", proc.stderr)
                self.assertEqual(calls, [])

    def test_curl_uses_globoff_for_token_and_metadata(self) -> None:
        cases = ((("instance-id",), 1), (("--v2", "instance-id"), 2))
        for args, expected_calls in cases:
            with self.subTest(args=args), tempfile.TemporaryDirectory() as tmp:
                proc, calls = run_metadata(Path(tmp).resolve(), self.bash, *args)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(len(calls), expected_calls)
                for call in calls:
                    self.assertIn("-g", call.split(), call)

    def test_globoff_keeps_env_urls_literal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            bindir, log = prepare_fake_curl(root)
            env = {
                "PATH": str(bindir),
                "HOME": str(root),
                "CURL_LOG": str(log),
                "METADATA_BASE": "http://127.0.0.1:8080/meta[1-2]",
                "TOKEN_URL": "http://127.0.0.1:8080/latest/api/token[1-2]",
                "LC_ALL": "C",
                "TERM": "dumb",
            }
            proc = subprocess.run(
                [self.bash, str(SCRIPT), "--v2", "region-id"],
                cwd=str(root),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=30,
            )
            calls = log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(calls), 2)
        for call in calls:
            self.assertIn("-g", call.split(), call)
        self.assertIn("http://127.0.0.1:8080/latest/api/token[1-2]", calls[0])
        self.assertIn("http://127.0.0.1:8080/meta[1-2]/region-id", calls[1])

    def test_metadata_base_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            bindir = root / "bin"
            bindir.mkdir()
            log = root / "curl.log"
            curl = bindir / "curl"
            curl.write_text(
                "#!/bin/sh\n"
                'printf "%s\\n" "$*" >> "$CURL_LOG"\n'
                'printf "i-override"\n',
                encoding="utf-8",
            )
            curl.chmod(0o755)
            env = {
                "PATH": str(bindir),
                "HOME": str(root),
                "CURL_LOG": str(log),
                "METADATA_BASE": "http://127.0.0.1:8080/meta",
                "LC_ALL": "C",
                "TERM": "dumb",
            }
            proc = subprocess.run(
                [self.bash, str(SCRIPT), "region-id"],
                cwd=str(root),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=30,
            )
            calls = log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "i-override")
        self.assertIn("http://127.0.0.1:8080/meta/region-id", calls[0])


if __name__ == "__main__":
    unittest.main()
