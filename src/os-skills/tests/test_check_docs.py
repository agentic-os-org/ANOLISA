#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""check_docs.py must judge a crawl by the cache it produced, not by exit code.

`crawl_docs.py` exits 0 even when every fetch failed, so a run that left the
cache empty (or still holding the pre-crawl pages) used to be reported as
`[成功] 文档已更新` and the unusable cache directory was recommended.
"""

import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

# Must precede the local import below: the flag is read by the loader while it
# compiles `check_docs`, and a .pyc written into the skill directory makes
# `test_raw_packaging` fail, because it walks the filesystem while the archive
# is built from tracked files only.
sys.dont_write_bytecode = True

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "others" / "anolisa-guide" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import check_docs
from doc_manifest import DOC_URLS


def write_cache(directory, stamp):
    directory.mkdir(parents=True, exist_ok=True)
    for name, _ in DOC_URLS:
        page = directory / f"{name}.md"
        page.write_text(
            f"# {name}\n\n**爬取时间**: {stamp:%Y-%m-%d %H:%M:%S}\n",
            encoding="utf-8",
        )


class TestRunCrawlVerdict(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.target = Path(self.tmpdir.name) / "reference"
        self.completed = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")

    def _run_crawl(self, completed=None):
        with (
            mock.patch.object(check_docs, "ensure_venv", return_value=Path(sys.executable)),
            mock.patch.object(check_docs.subprocess, "run", return_value=completed or self.completed),
        ):
            return check_docs.run_crawl(self.target)

    def test_silent_crawl_that_wrote_nothing_is_a_failure(self):
        self.target.mkdir()

        self.assertFalse(self._run_crawl())

    def test_crawl_that_left_the_cache_stale_is_a_failure(self):
        write_cache(self.target, datetime.now() - timedelta(days=30))

        self.assertFalse(self._run_crawl())

    def test_crawl_that_left_a_fresh_cache_is_success(self):
        write_cache(self.target, datetime.now())

        self.assertTrue(self._run_crawl())

    def test_non_zero_exit_is_still_a_failure(self):
        write_cache(self.target, datetime.now())
        failed = subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="boom")

        self.assertFalse(self._run_crawl(failed))


class TestCrawlTimeoutBudget(unittest.TestCase):
    def test_timeout_covers_the_crawler_worst_case(self):
        worst_case = len(DOC_URLS) * (30 + 0.5)

        self.assertGreater(check_docs.TIMEOUT, worst_case)


class TestMainFallbackBehavior(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name)
        self.static_dir = self.root / "static"
        self.cache_dir = self.root / "cache" / "reference"
        write_cache(self.static_dir, datetime.now() - timedelta(days=30))

    def test_stale_cache_crawl_failure_is_not_retried_twice(self):
        write_cache(self.cache_dir, datetime.now() - timedelta(days=30))

        with (
            mock.patch.object(check_docs, "STATIC_DIR", self.static_dir),
            mock.patch.object(check_docs, "CACHE_DIR", self.cache_dir),
            mock.patch.object(check_docs, "run_crawl", return_value=False) as crawl_mock,
        ):
            rc = check_docs.main()

        self.assertEqual(rc, 0)
        crawl_mock.assert_called_once_with(self.cache_dir)

    def test_uncreatable_cache_dir_falls_back_to_static_docs(self):
        blocker = self.root / "cache"
        blocker.write_text("not a directory", encoding="utf-8")

        with (
            mock.patch.object(check_docs, "STATIC_DIR", self.static_dir),
            mock.patch.object(check_docs, "CACHE_DIR", self.cache_dir),
            mock.patch.object(check_docs, "run_crawl", return_value=False) as crawl_mock,
        ):
            rc = check_docs.main()

        self.assertEqual(rc, 0)
        crawl_mock.assert_not_called()

    def test_setup_env_force_unlinks_symlink_without_touching_target(self):
        import setup_env

        target_dir = self.root / "real_target"
        target_dir.mkdir()
        sentinel = target_dir / "keep.txt"
        sentinel.write_text("keep", encoding="utf-8")
        venv_link = self.root / "venv_link"
        venv_link.symlink_to(target_dir)

        with (
            mock.patch.object(setup_env, "VENV_DIR", venv_link),
            mock.patch.object(setup_env, "check_venv", side_effect=[False, True]),
            mock.patch.object(setup_env, "create_venv", return_value=True),
            mock.patch.object(setup_env, "install_dependencies", return_value=True),
            mock.patch.object(sys, "argv", ["setup_env.py", "--force"]),
        ):
            with self.assertRaises(SystemExit) as ctx:
                setup_env.main()

        self.assertEqual(ctx.exception.code, 0)
        self.assertFalse(venv_link.is_symlink())
        self.assertTrue(sentinel.exists())


if __name__ == "__main__":
    unittest.main()
