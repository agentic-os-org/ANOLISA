#!/usr/bin/env python3
"""Regression tests for install-openclaw.sh compatibility wrapper argument handling."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

WRAPPER_SH = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "install-openclaw"
    / "scripts"
    / "install-openclaw.sh"
)
INSTALL_PY = WRAPPER_SH.with_name("install_openclaw.py")


class TestInstallOpenclawWrapper(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bash = shutil.which("bash")
        if not cls.bash:
            raise unittest.SkipTest("bash not available")
        if not WRAPPER_SH.is_file():
            raise unittest.SkipTest(f"missing wrapper: {WRAPPER_SH}")

    def _run_with_stub_python(self, argv: list[str]) -> tuple[subprocess.CompletedProcess[str], list[str] | None]:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out_json = root / "captured_argv.json"
            bindir = root / "bin"
            bindir.mkdir()
            stub_python = bindir / "python3"
            stub_python.write_text(
                f"#!{sys.executable}\n"
                "import json, os, sys\n"
                "with open(os.environ['CAPTURE_ARGV_PATH'], 'w', encoding='utf-8') as f:\n"
                "    json.dump(sys.argv[1:], f)\n",
                encoding="utf-8",
            )
            stub_python.chmod(0o755)

            env = dict(os.environ)
            env["PATH"] = f"{bindir}{os.pathsep}{env.get('PATH', '')}"
            env["CAPTURE_ARGV_PATH"] = str(out_json)

            proc = subprocess.run(
                [self.bash, str(WRAPPER_SH), *argv],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=30,
            )
            captured = (
                json.loads(out_json.read_text(encoding="utf-8"))
                if out_json.is_file()
                else None
            )
            return proc, captured

    def test_equals_syntax_for_apikey_and_provider_aliases(self) -> None:
        cases = [
            (["--apikey=sk-eq-1", "--provider=aliyun"], ["--api-key", "sk-eq-1", "--billing", "payg"]),
            (["--apikey=sk-eq-2", "--provider=coding-plan"], ["--api-key", "sk-eq-2", "--billing", "coding"]),
            (["--apikey=sk-eq-3", "--provider=token"], ["--api-key", "sk-eq-3", "--billing", "token"]),
            (["--apikey=sk-eq-4", "--provider=custom-gw"], ["--api-key", "sk-eq-4", "--provider-id", "custom-gw"]),
        ]
        for raw_args, expected_tail in cases:
            with self.subTest(raw_args=raw_args):
                proc, captured = self._run_with_stub_python(raw_args)
                self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                self.assertIsNotNone(captured)
                self.assertEqual(Path(captured[0]).resolve(), INSTALL_PY.resolve())
                self.assertEqual(captured[1:], expected_tail)

    def test_separate_token_syntax_preserved(self) -> None:
        proc, captured = self._run_with_stub_python(
            ["--apikey", "sk-sep", "--provider", "coding", "--dry-run"]
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertEqual(
            captured[1:], ["--api-key", "sk-sep", "--billing", "coding", "--dry-run"]
        )

    def test_empty_equals_values_fail_closed(self) -> None:
        for flag in ("--apikey=", "--provider="):
            with self.subTest(flag=flag):
                proc, captured = self._run_with_stub_python([flag])
                self.assertNotEqual(proc.returncode, 0)
                self.assertIsNone(captured)
                self.assertIn("missing value", proc.stderr)

    def test_missing_separate_values_fail_closed(self) -> None:
        for flag in ("--apikey", "--provider"):
            with self.subTest(flag=flag):
                proc, captured = self._run_with_stub_python([flag])
                self.assertNotEqual(proc.returncode, 0)
                self.assertIsNone(captured)
                self.assertIn("missing value", proc.stderr)

    def test_zero_arguments_invokes_python_cleanly(self) -> None:
        proc, captured = self._run_with_stub_python([])
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIsNotNone(captured)
        self.assertEqual(Path(captured[0]).resolve(), INSTALL_PY.resolve())
        self.assertEqual(captured[1:], [])

    def test_end_of_options_marker_stops_wrapper_translation(self) -> None:
        proc, captured = self._run_with_stub_python(
            ["--provider=coding", "--", "--apikey=literal", "--provider=literal"]
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertEqual(
            captured[1:],
            ["--billing", "coding", "--apikey=literal", "--provider=literal"],
        )

    def test_bare_end_of_options_marker_invokes_python_cleanly(self) -> None:
        proc, captured = self._run_with_stub_python(["--"])
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertEqual(captured[1:], [])

    def test_relative_wrapper_ignores_cdpath(self) -> None:
        proc = subprocess.run(
            [
                self.bash,
                str(WRAPPER_SH.relative_to(WRAPPER_SH.parents[1])),
                "--precheck-only",
                "--skip-install-openclaw",
                "--skip-gateway",
            ],
            cwd=WRAPPER_SH.parents[1],
            env={**os.environ, "CDPATH": "."},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("install_openclaw=skipped", proc.stdout)

    def test_real_python_accepts_help_after_end_of_options_marker(self) -> None:
        proc = subprocess.run(
            [self.bash, str(WRAPPER_SH), "--", "--help"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("--billing", proc.stdout)

    def test_real_python_accepts_translated_equals_args_with_help(self) -> None:
        proc = subprocess.run(
            [self.bash, str(WRAPPER_SH), "--apikey=sk-demo", "--provider=coding", "--help"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("--billing", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
