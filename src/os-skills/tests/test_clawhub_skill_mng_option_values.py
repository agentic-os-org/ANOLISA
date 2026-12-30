"""Regression tests for missing option values in the clawhub wrapper."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "others"
    / "clawhub-skill-mng"
    / "scripts"
    / "clawhub.sh"
)


def run_wrapper(root: Path, bash: str, *args: str):
    bindir = root / "bin"
    bindir.mkdir(exist_ok=True)
    log = root / "clawhub.log"
    log.unlink(missing_ok=True)
    clawhub = bindir / "clawhub"
    clawhub.write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "$*" >> "$CLAWHUB_LOG"\n',
        encoding="utf-8",
    )
    clawhub.chmod(0o755)
    env = {
        "PATH": str(bindir) + os.pathsep + os.environ.get("PATH", ""),
        "HOME": str(root),
        "CLAWHUB_LOG": str(log),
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


class ClawhubOptionValueTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not SCRIPT.is_file():
            raise unittest.SkipTest("missing script: %s" % SCRIPT)
        cls.bash = shutil.which("bash")
        if not cls.bash:
            raise unittest.SkipTest("bash not available")

    def test_missing_value_before_another_option_is_rejected(self) -> None:
        cases = (
            (("--dir", "--registry", "foo", "list"), "--dir"),
            (("--registry", "--dir", "foo", "list"), "--registry"),
            (("--workdir", "--site", "foo", "list"), "--workdir"),
            (("--site", "--workdir", "foo", "list"), "--site"),
            (("--dir", "--", "list"), "--dir"),
            (("--dir", "-foo", "list"), "--dir"),
            (("--dir", "", "list"), "--dir"),
            (("--registry", "", "list"), "--registry"),
            (("--workdir", "", "list"), "--workdir"),
            (("--site", "", "list"), "--site"),
            (("--dir=", "list"), "--dir"),
            (("--registry=", "list"), "--registry"),
            (("--workdir=", "list"), "--workdir"),
            (("--site=", "list"), "--site"),
        )
        for args, option in cases:
            with self.subTest(args=args), tempfile.TemporaryDirectory() as tmp:
                proc, calls = run_wrapper(Path(tmp).resolve(), self.bash, *args)
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertIn("missing value for %s" % option, proc.stderr)
                self.assertEqual(calls, [])

    def test_trailing_option_without_value_is_rejected(self) -> None:
        for option in ("--dir", "--registry", "--workdir", "--site"):
            with self.subTest(option=option), tempfile.TemporaryDirectory() as tmp:
                proc, calls = run_wrapper(Path(tmp).resolve(), self.bash, option)
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertIn("missing value for %s" % option, proc.stderr)
                self.assertEqual(calls, [])

    def test_valid_option_values_still_forward(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proc, calls = run_wrapper(
                root,
                self.bash,
                "--dir",
                "/custom",
                "--registry",
                "https://registry.example.test",
                "list",
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            calls,
            ["--dir /custom --registry https://registry.example.test list"],
        )

    def test_valid_equals_option_values_still_forward(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proc, calls = run_wrapper(
                root,
                self.bash,
                "--dir=/custom",
                "--registry=https://registry.example.test",
                "list",
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            calls,
            ["--dir=/custom --registry=https://registry.example.test list"],
        )

    def test_empty_command_token_is_rejected_before_invocation(self) -> None:
        for args in (("", "search"), ("--dir", "/tmp", "")):
            with self.subTest(args=args), tempfile.TemporaryDirectory() as tmp:
                proc, calls = run_wrapper(Path(tmp).resolve(), self.bash, *args)
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertIn("Usage:", proc.stderr)
                self.assertEqual(calls, [])

    def test_empty_arguments_after_command_are_forwarded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc, calls = run_wrapper(Path(tmp).resolve(), self.bash, "search", "")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0].startswith("search "))


if __name__ == "__main__":
    unittest.main()
