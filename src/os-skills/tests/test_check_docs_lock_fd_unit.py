#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Unit checks that run_crawl moves a low lock descriptor above stdio."""
from __future__ import annotations

import fcntl
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "others" / "anolisa-guide" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import check_docs


def write_cache(directory, stamp):
    directory.mkdir(parents=True, exist_ok=True)
    for index, name in enumerate(check_docs.REQUIRED_DOC_NAMES):
        (directory / f"{name}.md").write_text(
            f"# Page {index}\n\n**爬取时间**: {stamp:%Y-%m-%d %H:%M:%S}\n",
            encoding="utf-8",
        )


class LockFdUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.target = Path(self.tmpdir.name) / "reference"

    def run_crawl_with_lock_fd(self, lock_fd):
        completed = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")

        def fake_run(*args, **kwargs):
            write_cache(self.target, datetime.now())
            return completed

        helpers = (
            lambda *a, **k: (lock_fd, False),
            lambda fd: None,
            "ANOLISA_GUIDE_LOCK_FD",
        )
        with (
            mock.patch.object(check_docs, "ensure_venv", return_value=Path(sys.executable)),
            mock.patch.object(check_docs, "_load_dir_lock_helpers", return_value=helpers),
            mock.patch.object(check_docs.subprocess, "run", side_effect=fake_run) as run_mock,
        ):
            result = check_docs.run_crawl(self.target)
        return result, run_mock

    def test_low_lock_fd_is_duplicated_above_stdio(self):
        with (
            mock.patch("fcntl.fcntl", return_value=9) as fcntl_mock,
            mock.patch.object(check_docs.os, "close") as close_mock,
        ):
            result, run_mock = self.run_crawl_with_lock_fd(1)
        self.assertTrue(result)
        fcntl_mock.assert_called_once_with(1, fcntl.F_DUPFD, 3)
        close_mock.assert_called_once_with(1)
        kwargs = run_mock.call_args.kwargs
        self.assertEqual(kwargs["env"]["ANOLISA_GUIDE_LOCK_FD"], "9")
        self.assertEqual(kwargs["pass_fds"], (9,))

    def test_safe_lock_fd_is_passed_through(self):
        result, run_mock = self.run_crawl_with_lock_fd(4)
        self.assertTrue(result)
        kwargs = run_mock.call_args.kwargs
        self.assertEqual(kwargs["env"]["ANOLISA_GUIDE_LOCK_FD"], "4")
        self.assertEqual(kwargs["pass_fds"], (4,))

    def test_negative_lock_fd_is_not_exported(self):
        result, run_mock = self.run_crawl_with_lock_fd(-1)
        self.assertTrue(result)
        kwargs = run_mock.call_args.kwargs
        self.assertNotIn("ANOLISA_GUIDE_LOCK_FD", kwargs["env"])
        self.assertNotIn("pass_fds", kwargs)


if __name__ == "__main__":
    unittest.main()
