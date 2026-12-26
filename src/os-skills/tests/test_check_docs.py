#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""check_docs.py must judge a crawl by the cache it produced, not by exit code.

`crawl_docs.py` exits 0 even when every fetch failed, so a run that left the
cache empty (or still holding the pre-crawl pages) used to be reported as
`[成功] 文档已更新` and the unusable cache directory was recommended.
"""

import contextlib
import io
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

    def test_non_zero_exit_keeps_stdout_and_stderr_failure_reasons(self):
        write_cache(self.target, datetime.now())
        failed = subprocess.CompletedProcess(
            args=[],
            returncode=1,
            stderr="错误: 1/13 篇文档爬取失败\n",
            stdout="[faq] /zh/alinux/faq\n  ❌ 获取失败: HTTPSConnectionPool(...)\n",
        )
        out = io.StringIO()
        with (
            mock.patch.object(check_docs, "ensure_venv", return_value=Path(sys.executable)),
            mock.patch.object(check_docs.subprocess, "run", return_value=failed),
            contextlib.redirect_stdout(out),
        ):
            ok = check_docs.run_crawl(self.target)

        text = out.getvalue()
        self.assertFalse(ok)
        self.assertIn("错误: 1/13 篇文档爬取失败", text)
        self.assertIn("❌ 获取失败: HTTPSConnectionPool", text)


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

    def test_partial_refresh_falls_back_to_static_docs(self) -> None:
        def partial_refresh(*args, **kwargs):
            write_cache(self.cache_dir, datetime.now())
            (self.cache_dir / f"{DOC_URLS[-1][0]}.md").unlink()
            (self.cache_dir / "unrelated.md").write_text("# Extra", encoding="utf-8")
            return subprocess.CompletedProcess(args=[], returncode=0)

        output = io.StringIO()
        with (
            mock.patch.object(check_docs, "STATIC_DIR", self.static_dir),
            mock.patch.object(check_docs, "CACHE_DIR", self.cache_dir),
            mock.patch.object(check_docs, "ensure_venv", return_value=Path(sys.executable)),
            mock.patch.object(check_docs.subprocess, "run", side_effect=partial_refresh) as crawl,
            contextlib.redirect_stdout(output),
        ):
            self.assertEqual(check_docs.main(), 0)
        crawl.assert_called_once()
        self.assertIn(f"{DOC_URLS[-1][0]}.md", output.getvalue())
        self.assertEqual(output.getvalue().strip().splitlines()[-1], str(self.static_dir))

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

    def test_ensure_venv_timeout_exceeds_setup_env_budget(self):
        import setup_env

        captured = {}

        def fake_run(cmd, **kwargs):
            captured["timeout"] = kwargs["timeout"]
            return mock.Mock(returncode=0, stderr="")

        with (
            mock.patch.object(check_docs, "check_venv", side_effect=[False, True]),
            mock.patch.object(check_docs.subprocess, "run", side_effect=fake_run),
        ):
            result = check_docs.ensure_venv()

        self.assertEqual(result, check_docs.get_venv_python())
        min_budget = (
            setup_env.VENV_LOCK_TIMEOUT
            + setup_env.VENV_CREATE_TIMEOUT
            + setup_env.PIP_INSTALL_TIMEOUT
            + 10
        )
        self.assertGreaterEqual(captured["timeout"], min_budget)

    def test_setup_env_create_venv_clears_existing_dir_only(self):
        import setup_env

        base_dir, venv_dir = self.root / "anolisa", self.root / "anolisa" / ".venv"
        cache_dir = base_dir / "skills" / "anolisa-guide" / "reference"
        ok = subprocess.CompletedProcess(args=[], returncode=0, stdout=b"", stderr=b"")
        with mock.patch.object(setup_env, "USER_CACHE_DIR", base_dir), mock.patch.object(setup_env, "VENV_DIR", venv_dir), mock.patch.object(setup_env, "CACHE_DIR", cache_dir), mock.patch.object(setup_env.subprocess, "run", return_value=ok) as run_mock:
            self.assertTrue(setup_env.create_venv())
            fresh_cmd = run_mock.call_args[0][0]
            (venv_dir / "bin").mkdir(parents=True)
            (venv_dir / "bin" / "python").symlink_to(self.root / "removed-python")
            self.assertTrue(setup_env.create_venv())
            existing_cmd = run_mock.call_args[0][0]
        self.assertEqual(fresh_cmd, [sys.executable, "-m", "venv", str(venv_dir)])
        self.assertEqual(existing_cmd, [sys.executable, "-m", "venv", "--clear", str(venv_dir)])

    def test_setup_env_create_venv_blocks_symlinked_managed_subdir(self):
        import setup_env

        base_dir, venv_dir, external_dir = self.root / "anolisa", self.root / "anolisa" / ".venv", self.root / "external_subdir"
        external_dir.mkdir()
        sentinel = external_dir / "keep.txt"
        sentinel.write_text("keep", encoding="utf-8")
        venv_dir.mkdir(parents=True)
        (venv_dir / "bin").symlink_to(external_dir)
        with mock.patch.object(setup_env, "USER_CACHE_DIR", base_dir), mock.patch.object(setup_env, "VENV_DIR", venv_dir), mock.patch.object(setup_env, "CACHE_DIR", base_dir / "cache"), mock.patch.object(setup_env.subprocess, "run") as run_mock:
            self.assertFalse(setup_env.create_venv())
        run_mock.assert_not_called()
        self.assertTrue(sentinel.exists())

    def test_inaccessible_cache_dir_stat_falls_back_to_static_docs(self):
        real_is_dir = Path.is_dir

        def deny_dir(path_obj):
            if path_obj == self.cache_dir:
                raise PermissionError(13, "Permission denied", str(path_obj))
            return real_is_dir(path_obj)

        with mock.patch.object(check_docs, "STATIC_DIR", self.static_dir), mock.patch.object(check_docs, "USER_CACHE_DIR", self.root / "cache"), mock.patch.object(check_docs, "CACHE_DIR", self.cache_dir), mock.patch.object(check_docs, "run_crawl", return_value=False) as crawl_mock, mock.patch.object(Path, "is_dir", deny_dir):
            self.assertEqual(check_docs.main(), 0)
        crawl_mock.assert_not_called()

    def test_main_empty_argv_uses_same_fallback_path_as_default_call(self):
        write_cache(self.cache_dir, datetime.now() - timedelta(days=30))
        out = io.StringIO()
        with mock.patch.object(check_docs, "STATIC_DIR", self.static_dir), mock.patch.object(
            check_docs, "CACHE_DIR", self.cache_dir
        ), mock.patch.object(check_docs, "run_crawl", return_value=False) as crawl_mock, contextlib.redirect_stdout(out):
            rc = check_docs.main([])
        self.assertEqual(rc, 0, out.getvalue())
        self.assertEqual(out.getvalue().strip().splitlines()[-1], str(self.static_dir))
        crawl_mock.assert_called_once_with(self.cache_dir)

    def test_main_rejects_unrecognized_cli_args_without_running_crawl(self):
        for bad_argv in (["--bogus-flag"], ["unexpected-arg"], ["--"]):
            with self.subTest(argv=bad_argv):
                err = io.StringIO()
                with mock.patch.object(check_docs, "STATIC_DIR", self.static_dir), mock.patch.object(
                    check_docs, "CACHE_DIR", self.cache_dir
                ), mock.patch.object(check_docs, "run_crawl") as crawl_mock, contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
                    check_docs.main(bad_argv)
                self.assertEqual(ctx.exception.code, 2, f"expected argparse exit code 2 for {bad_argv!r}")
                self.assertIn("unrecognized arguments:", err.getvalue())
                crawl_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
