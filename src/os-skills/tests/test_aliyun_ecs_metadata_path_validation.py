"""Regression tests for metadata path validation in get-metadata.sh."""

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


def prepare_fake_curl(root: Path) -> tuple[Path, Path]:
    bindir = root / "bin"
    bindir.mkdir(exist_ok=True)
    log = root / "curl.log"
    log.unlink(missing_ok=True)
    curl = bindir / "curl"
    curl.write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "$*" >> "$CURL_LOG"\n'
        'printf "i-123456"\n',
        encoding="utf-8",
    )
    curl.chmod(0o755)
    return bindir, log


def run_metadata(root: Path, bash: str, *args: str):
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


class MetadataPathValidationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not SCRIPT.is_file():
            raise unittest.SkipTest("missing script: %s" % SCRIPT)
        cls.bash = shutil.which("bash")
        if not cls.bash:
            raise unittest.SkipTest("bash not available")

    def test_rejects_empty_and_url_reserved_paths_before_curl(self) -> None:
        paths = (
            "",
            "instance-id#frag",
            "foo?bar",
            "foo%2e%2e/bar",
            "foo bar",
            "foo\tbar",
            "foo\x01bar",
            "foo\\bar",
        )
        for path in paths:
            with self.subTest(path=path), tempfile.TemporaryDirectory() as tmp:
                proc, calls = run_metadata(Path(tmp).resolve(), self.bash, path)
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertIn("Invalid metadata path", proc.stderr)
                self.assertEqual(calls, [])

    def test_rejects_curl_glob_characters_before_curl(self) -> None:
        paths = ["foo[1-2]", "foo]", "foo["]
        if os.name != "nt":
            # MSYS bash expands or strips braces in argv before the script sees them.
            paths.extend(("foo{a,b}", "foo{", "foo}"))
        for path in paths:
            with self.subTest(path=path), tempfile.TemporaryDirectory() as tmp:
                proc, calls = run_metadata(Path(tmp).resolve(), self.bash, path)
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertIn("Invalid metadata path", proc.stderr)
                self.assertEqual(calls, [])

    def test_rejects_leading_slash_and_parent_segments(self) -> None:
        for path in ("/instance-id", "../instance-id", "network/../../instance-id"):
            with self.subTest(path=path), tempfile.TemporaryDirectory() as tmp:
                proc, calls = run_metadata(Path(tmp).resolve(), self.bash, path)
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertIn("Invalid metadata path", proc.stderr)
                self.assertEqual(calls, [])

    def test_valid_paths_still_fetch_metadata(self) -> None:
        for args, expected_calls in (
            (("instance-id",), 1),
            (("network/interfaces/macs/",), 1),
            (("--v2", "instance-id"), 2),
        ):
            with self.subTest(args=args), tempfile.TemporaryDirectory() as tmp:
                proc, calls = run_metadata(Path(tmp).resolve(), self.bash, *args)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout.strip(), "i-123456")
                self.assertEqual(len(calls), expected_calls)


if __name__ == "__main__":
    unittest.main()
