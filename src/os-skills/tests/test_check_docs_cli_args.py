#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Regression tests for CLI argument parsing in anolisa-guide/scripts/check_docs.py.

Unlike sibling scripts ``setup_env.py`` and ``crawl_docs.py``, ``check_docs.py``
previously ignored command-line arguments: ``--help`` / ``-h`` ran the full
freshness/venv/crawl workflow, and unknown flags or positionals exited 0 instead of 2.
"""

from __future__ import annotations

import argparse, contextlib, io, os, shutil, subprocess, sys, tempfile, unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Sequence
from unittest import mock

# Must precede local imports so importing check_docs writes no __pycache__ into the skill tree.
sys.dont_write_bytecode = True

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "others" / "anolisa-guide" / "scripts"
CHECK_DOCS_SCRIPT = SCRIPTS_DIR / "check_docs.py"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import check_docs

REQUIRED_PAGE_COUNT = 13


def _write_reference_pages(directory: Path, stamp: datetime, count: int = REQUIRED_PAGE_COUNT) -> None:
    """Populate a temporary reference directory with timestamped Markdown pages."""
    directory.mkdir(parents=True, exist_ok=True)
    formatted = stamp.astimezone(timezone.utc).isoformat(timespec="seconds")
    for index in range(count):
        (directory / f"page_{index:02d}.md").write_text(f"# Page {index}\n\n**爬取时间**: {formatted}\n", encoding="utf-8")


def _run_check_docs_subprocess(script_path: Path, args: Sequence[str], fake_home: Path) -> subprocess.CompletedProcess:
    """Execute check_docs.py as an isolated offline subprocess with a temporary HOME."""
    env = dict(os.environ, HOME=str(fake_home), PYTHONDONTWRITEBYTECODE="1")
    return subprocess.run(
        [sys.executable, "-B", str(script_path), *args], cwd=str(fake_home), env=env, capture_output=True, text=True, timeout=15
    )


class TestCheckDocsCliSubprocess(unittest.TestCase):
    """End-to-end offline CLI checks against the real check_docs.py entrypoint."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name)
        self.fake_home = self.root / "home"
        self.fake_home.mkdir()

    def test_help_and_short_help_exit_zero_with_usage_and_no_side_effects(self) -> None:
        for flag in ("--help", "-h"):
            with self.subTest(flag=flag):
                result = _run_check_docs_subprocess(CHECK_DOCS_SCRIPT, [flag], self.fake_home)
                self.assertEqual(result.returncode, 0, f"{flag} should exit 0, got stderr={result.stderr!r}")
                self.assertEqual(result.stderr, "", f"{flag} should not write diagnostics to stderr")
                self.assertIn("usage: check_docs.py", result.stdout)
                self.assertIn("-h, --help", result.stdout)
                for marker in ("[使用静态]", "[创建缓存]", "[使用缓存]", "[兜底]"):
                    self.assertNotIn(marker, result.stdout)
                self.assertFalse((self.fake_home / ".cache").exists(), f"{flag} must not create cache directories")

    def test_unknown_flags_and_positionals_exit_two_without_creating_cache(self) -> None:
        invalid_invocations = (
            ["--bogus-flag"], ["--output-dir", str(self.root / "unused")], ["--check"], ["--force"], ["-z"],
            ["--unknown=value"], ["extra-positional"], ["first-arg", "second-arg"], ["--"], ["--", "after-sep"],
        )
        for args in invalid_invocations:
            with self.subTest(args=args):
                result = _run_check_docs_subprocess(CHECK_DOCS_SCRIPT, args, self.fake_home)
                self.assertEqual(result.returncode, 2, f"expected exit 2 for {args!r}, got stdout={result.stdout!r}")
                self.assertEqual(result.stdout, "", f"rejected args {args!r} should produce empty stdout")
                self.assertIn("usage: check_docs.py", result.stderr)
                self.assertIn("unrecognized arguments:", result.stderr)
                self.assertFalse((self.fake_home / ".cache").exists(), f"rejected args {args!r} must not create cache")

    def test_no_cli_arguments_selects_fresh_static_docs_offline(self) -> None:
        scripts_copy, static_copy = self.root / "skill-copy" / "scripts", self.root / "skill-copy" / "reference"
        shutil.copytree(SCRIPTS_DIR, scripts_copy)
        _write_reference_pages(static_copy, datetime.now(timezone.utc))
        result = _run_check_docs_subprocess(scripts_copy / "check_docs.py", [], self.fake_home)
        self.assertEqual(result.returncode, 0, f"no-arg run should exit 0, got stderr={result.stderr!r}")
        self.assertEqual(result.stderr, "", "clean no-arg static run should not write to stderr")
        lines = result.stdout.strip().splitlines()
        self.assertGreaterEqual(len(lines), 2, f"expected status + path output, got {result.stdout!r}")
        self.assertIn("[使用静态]", lines[0])
        self.assertEqual(Path(lines[-1]).resolve(), static_copy.resolve())
        self.assertFalse((self.fake_home / ".cache").exists())


class TestCheckDocsMainArgvApi(unittest.TestCase):
    """Direct unit tests for check_docs.main(argv=...) and parser compatibility."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name)
        self.static_dir, self.cache_dir = self.root / "static", self.root / "cache" / "skills" / "anolisa-guide" / "reference"

    def test_build_arg_parser_exposes_consistent_prog_and_help_text(self) -> None:
        parser = check_docs._build_arg_parser()
        self.assertIsInstance(parser, argparse.ArgumentParser)
        self.assertEqual(parser.prog, "check_docs.py")
        help_text = parser.format_help()
        self.assertIn("usage: check_docs.py", help_text)
        self.assertIn("-h, --help", help_text)
        self.assertTrue(bool(parser.description and parser.description.strip()))

    def test_main_none_argv_and_empty_argv_preserve_static_and_cache_selection(self) -> None:
        _write_reference_pages(self.static_dir, datetime.now(timezone.utc))
        for call_mode in ("omitted", "explicit-none"):
            with self.subTest(call_mode=call_mode):
                out = io.StringIO()
                with mock.patch.object(sys, "argv", ["unittest", "discover", "--bogus-runner-flag", "extra"]), mock.patch.object(check_docs, "STATIC_DIR", self.static_dir), mock.patch.object(check_docs, "CACHE_DIR", self.cache_dir), mock.patch.object(check_docs, "USER_CACHE_DIR", self.root / "cache"), contextlib.redirect_stdout(out):
                    rc = check_docs.main() if call_mode == "omitted" else check_docs.main(None)
                self.assertEqual((rc, out.getvalue().strip().splitlines()[-1]), (0, str(self.static_dir)))
                self.assertIn("[使用静态]", out.getvalue())

        _write_reference_pages(self.static_dir, datetime.now(timezone.utc) - timedelta(days=30))
        _write_reference_pages(self.cache_dir, datetime.now(timezone.utc))
        for empty_argv in ([], ()):
            with self.subTest(argv=empty_argv):
                out = io.StringIO()
                with mock.patch.object(check_docs, "STATIC_DIR", self.static_dir), mock.patch.object(check_docs, "CACHE_DIR", self.cache_dir), mock.patch.object(check_docs, "USER_CACHE_DIR", self.root / "cache"), mock.patch.object(check_docs, "run_crawl") as crawl_mock, contextlib.redirect_stdout(out):
                    rc = check_docs.main(empty_argv)
                self.assertEqual((rc, out.getvalue().strip().splitlines()[-1]), (0, str(self.cache_dir)))
                self.assertIn("[使用缓存]", out.getvalue())
                crawl_mock.assert_not_called()

    def test_main_help_and_invalid_argv_exit_before_freshness_or_crawl(self) -> None:
        cases = (
            (["--help"], 0, "usage: check_docs.py", ""), (["-h"], 0, "usage: check_docs.py", ""),
            (["--bogus"], 2, "", "unrecognized arguments:"), (["--output-dir=/tmp/ignored"], 2, "", "unrecognized arguments:"),
            (["stray-positional"], 2, "", "unrecognized arguments:"), (["--", "stray"], 2, "", "unrecognized arguments:"),
        )
        for argv, expected_code, stdout_marker, stderr_marker in cases:
            with self.subTest(argv=argv):
                out, err = io.StringIO(), io.StringIO()
                with mock.patch.object(check_docs, "check_freshness", side_effect=AssertionError("must not inspect docs")), mock.patch.object(check_docs, "run_crawl", side_effect=AssertionError("must not crawl")), mock.patch.object(check_docs, "ensure_venv", side_effect=AssertionError("must not touch venv")), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
                    check_docs.main(argv)
                self.assertEqual(ctx.exception.code, expected_code, f"unexpected exit code for {argv!r}")
                self.assertIn(stdout_marker, out.getvalue()) if stdout_marker else self.assertEqual(out.getvalue(), "")
                self.assertIn(stderr_marker, err.getvalue()) if stderr_marker else self.assertEqual(err.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
