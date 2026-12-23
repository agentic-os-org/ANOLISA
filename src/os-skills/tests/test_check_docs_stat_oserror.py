#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Regression tests for OSError handling in check_docs.py cache and venv stat checks.

When an ancestor of the user cache or virtualenv directory is unsearchable (mode 0o000/0o400)
or triggers a filesystem stat OSError, Path.is_symlink(), Path.is_dir(), and Path.exists()
raise PermissionError/OSError instead of returning False. check_docs.py must fail closed
on symlink checks, treat the venv as unready, emit a diagnostic, and fall back to static docs.
"""

from __future__ import annotations

import errno, io, os, sys, tempfile, unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Optional
from unittest import mock

# Must precede importing check_docs so test discovery writes no .pyc into tracked skill dirs.
sys.dont_write_bytecode = True
SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "others" / "anolisa-guide" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import check_docs


def _write_stale_static_docs(directory: Path, count: int = 13) -> None:
    """Create a complete but stale static reference directory so main() reaches cache checks."""
    directory.mkdir(parents=True, exist_ok=True)
    stale = datetime.now() - timedelta(days=30)
    for idx in range(count):
        (directory / f"page{idx}.md").write_text(f"# Page {idx}\n\n**爬取时间**: {stale:%Y-%m-%d %H:%M:%S}\n", encoding="utf-8")


def _deny_matching(method: Callable[[Path], bool], predicate: Callable[[Path], bool]) -> Callable[[Path], bool]:
    """Wrap a Path stat method so matching paths raise EACCES PermissionError."""
    def _wrapped(path_obj: Path) -> bool:
        if predicate(path_obj):
            raise PermissionError(errno.EACCES, "Permission denied", str(path_obj))
        return method(path_obj)
    return _wrapped


class TestCheckDocsStatOSError(unittest.TestCase):
    """Verify cache and venv stat OSError paths degrade cleanly without crashing."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name)
        self.static_dir = self.root / "static"
        self.user_cache_dir = self.root / ".cache" / "anolisa"
        self.cache_dir = self.user_cache_dir / "skills" / "anolisa-guide" / "reference"
        self.venv_dir = self.user_cache_dir / ".venv"
        _write_stale_static_docs(self.static_dir)

    def _run_main(self, static_dir: Optional[Path] = None, attr: Optional[str] = None, pred: Optional[Callable[[Path], bool]] = None):
        out, target_static = io.StringIO(), static_dir or self.static_dir
        cm = mock.patch.object(Path, attr, _deny_matching(getattr(Path, attr), pred)) if (attr and pred) else mock.patch.dict(os.environ, {})
        with mock.patch.object(check_docs, "STATIC_DIR", target_static), mock.patch.object(check_docs, "USER_CACHE_DIR", self.user_cache_dir), mock.patch.object(check_docs, "CACHE_DIR", self.cache_dir), mock.patch.object(check_docs, "run_crawl") as crawl_mock, cm, redirect_stdout(out):
            return check_docs.main(), out.getvalue(), crawl_mock

    def test_has_symlink_cache_path_fails_closed_on_permission_error(self) -> None:
        deny = _deny_matching(Path.is_symlink, lambda p: p in (self.cache_dir, self.user_cache_dir / "skills"))
        with mock.patch.object(Path, "is_symlink", deny):
            self.assertTrue(check_docs._has_symlink_cache_path(self.cache_dir, self.user_cache_dir))

    def test_main_falls_back_to_static_when_cache_stat_raises_permission_error(self) -> None:
        for attr, pred in (("is_symlink", lambda p: str(p).startswith(str(self.user_cache_dir))), ("is_dir", lambda p: p == self.cache_dir)):
            with self.subTest(stat_call=attr):
                rc, output, crawl_mock = self._run_main(attr=attr, pred=pred)
                self.assertEqual(rc, 0, output)
                self.assertIn("[警告] 无法访问缓存目录:", output)
                self.assertIn("[兜底] 使用静态文档", output)
                self.assertEqual(output.strip().splitlines()[-1], str(self.static_dir))
                crawl_mock.assert_not_called()

    def test_main_returns_error_when_cache_stat_fails_and_static_unavailable(self) -> None:
        rc, output, crawl_mock = self._run_main(static_dir=self.root / "missing-static", attr="is_symlink", pred=lambda p: str(p).startswith(str(self.user_cache_dir)))
        self.assertEqual(rc, 1, output)
        self.assertIn("[警告] 无法访问缓存目录:", output)
        self.assertIn("[错误] 无法获取文档", output)
        crawl_mock.assert_not_called()

    def test_check_venv_returns_false_on_permission_error_for_every_stat_probe(self) -> None:
        (self.venv_dir / "bin").mkdir(parents=True)
        venv_python = self.venv_dir / "bin" / "python"
        venv_python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        for attr, target in (("is_symlink", self.venv_dir.parent), ("is_dir", self.venv_dir), ("is_dir", self.venv_dir / "bin"), ("exists", venv_python)):
            with self.subTest(probe=attr, target=target.name):
                deny = _deny_matching(getattr(Path, attr), lambda p, t=target: p == t)
                with mock.patch.object(check_docs, "VENV_DIR", self.venv_dir), mock.patch.object(Path, attr, deny), mock.patch.object(check_docs.subprocess, "run") as run_mock:
                    self.assertFalse(check_docs.check_venv())
                    run_mock.assert_not_called()

    def test_ensure_venv_and_run_crawl_degrade_cleanly_on_venv_stat_oserror(self) -> None:
        deny = _deny_matching(Path.is_symlink, lambda p: p in (self.venv_dir.parent, self.venv_dir, self.venv_dir / "bin"))
        failed_setup = check_docs.subprocess.CompletedProcess(["python3", "setup_env.py"], 1, "", "[失败] Permission denied")
        out = io.StringIO()
        with mock.patch.object(check_docs, "VENV_DIR", self.venv_dir), mock.patch.object(Path, "is_symlink", deny), mock.patch.object(check_docs.subprocess, "run", return_value=failed_setup), redirect_stdout(out):
            self.assertFalse(check_docs.run_crawl(self.cache_dir))
        self.assertIn("[失败] Permission denied", out.getvalue())
        self.assertIn("[错误] 无法创建虚拟环境", out.getvalue())

    def test_real_kernel_enametoolong_oserror_handled_without_mocking(self) -> None:
        oversized_base = self.root / ("a" * 300)
        oversized_cache, oversized_venv = oversized_base / "skills" / "anolisa-guide" / "reference", oversized_base / ".venv"
        self.assertTrue(check_docs._has_symlink_cache_path(oversized_cache, oversized_base))
        out = io.StringIO()
        with mock.patch.object(check_docs, "STATIC_DIR", self.static_dir), mock.patch.object(check_docs, "USER_CACHE_DIR", oversized_base), mock.patch.object(check_docs, "CACHE_DIR", oversized_cache), mock.patch.object(check_docs, "VENV_DIR", oversized_venv), mock.patch.object(check_docs, "run_crawl") as crawl_mock, redirect_stdout(out):
            self.assertFalse(check_docs.check_venv())
            rc = check_docs.main()
        self.assertEqual(rc, 0, out.getvalue())
        self.assertIn("[警告] 无法访问缓存目录:", out.getvalue())
        self.assertEqual(out.getvalue().strip().splitlines()[-1], str(self.static_dir))
        crawl_mock.assert_not_called()

    @unittest.skipIf(os.name != "posix" or (hasattr(os, "geteuid") and os.geteuid() == 0), "Unsearchable 0o000 ancestor EACCES requires a non-root POSIX process")
    def test_real_posix_unsearchable_cache_and_venv_ancestors_degrade_cleanly(self) -> None:
        locked_root = self.root / "locked-cache-root"
        locked_cache, locked_venv = locked_root / "skills" / "anolisa-guide" / "reference", locked_root / ".venv"
        (locked_venv / "bin").mkdir(parents=True)
        (locked_venv / "bin" / "python").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        locked_cache.mkdir(parents=True)
        self.addCleanup(lambda: locked_root.chmod(0o700))
        locked_root.chmod(0o000)
        out = io.StringIO()
        with mock.patch.object(check_docs, "STATIC_DIR", self.static_dir), mock.patch.object(check_docs, "USER_CACHE_DIR", locked_root), mock.patch.object(check_docs, "CACHE_DIR", locked_cache), mock.patch.object(check_docs, "VENV_DIR", locked_venv), mock.patch.object(check_docs, "run_crawl") as crawl_mock, redirect_stdout(out):
            self.assertTrue(check_docs._has_symlink_cache_path(locked_cache, locked_root))
            self.assertFalse(check_docs.check_venv())
            rc = check_docs.main()
        self.assertEqual(rc, 0, out.getvalue())
        self.assertIn("[警告] 无法访问缓存目录:", out.getvalue())
        self.assertEqual(out.getvalue().strip().splitlines()[-1], str(self.static_dir))
        crawl_mock.assert_not_called()

    def test_main_degrades_cleanly_when_static_stat_raises_permission_error(self) -> None:
        for attr in ("is_symlink", "is_dir"):
            with self.subTest(stat_call=attr):
                with mock.patch.object(check_docs, "run_crawl", return_value=False) as crawl_mock:
                    out = io.StringIO()
                    deny = _deny_matching(getattr(Path, attr), lambda p: p == self.static_dir)
                    with (
                        mock.patch.object(check_docs, "STATIC_DIR", self.static_dir),
                        mock.patch.object(check_docs, "USER_CACHE_DIR", self.user_cache_dir),
                        mock.patch.object(check_docs, "CACHE_DIR", self.cache_dir),
                        mock.patch.object(Path, attr, deny),
                        redirect_stdout(out),
                    ):
                        rc = check_docs.main()
                output = out.getvalue()
                self.assertEqual(rc, 1, output)
                self.assertIn("[警告] 无法访问静态文档目录:", output)
                self.assertIn("[错误] 无法获取文档", output)
                crawl_mock.assert_called_once_with(self.cache_dir)

    def test_main_uses_fresh_cache_when_static_stat_hits_enametoolong(self) -> None:
        oversized_static = self.root / ("s" * 300)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        now_text = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        for idx in range(13):
            (self.cache_dir / f"page{idx}.md").write_text(
                f"# Page {idx}\n\n**爬取时间**: {now_text}\n",
                encoding="utf-8",
            )
        rc, output, crawl_mock = self._run_main(static_dir=oversized_static)
        self.assertEqual(rc, 0, output)
        self.assertIn("[警告] 无法访问静态文档目录:", output)
        self.assertIn("[使用缓存]", output)
        self.assertEqual(output.strip().splitlines()[-1], str(self.cache_dir))
        crawl_mock.assert_not_called()

    def test_main_handles_permission_error_on_static_exists_when_missing(self) -> None:
        missing_static = self.root / "missing-static"
        with mock.patch.object(check_docs, "run_crawl", return_value=False) as crawl_mock:
            out = io.StringIO()
            deny = _deny_matching(Path.exists, lambda p: p == missing_static)
            with (
                mock.patch.object(check_docs, "STATIC_DIR", missing_static),
                mock.patch.object(check_docs, "USER_CACHE_DIR", self.user_cache_dir),
                mock.patch.object(check_docs, "CACHE_DIR", self.cache_dir),
                mock.patch.object(Path, "exists", deny),
                redirect_stdout(out),
            ):
                rc = check_docs.main()
        output = out.getvalue()
        self.assertEqual(rc, 1, output)
        self.assertIn("[警告] 无法访问静态文档目录:", output)
        self.assertIn("[错误] 无法获取文档", output)
        crawl_mock.assert_called_once_with(self.cache_dir)


class CheckDocsUnreadableMarkdownStatTests(unittest.TestCase):
    """Read failures on cached markdown pages surface as cache errors."""

    def _cache(self, directory: Path, count: int = 14) -> Path:
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        for index in range(count):
            (directory / f"doc{index}.md").write_text(
                f"**爬取时间**: {stamp}\n\npage {index}\n", encoding="utf-8"
            )
        return directory

    def test_permission_error_while_reading_a_page_names_that_page(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = self._cache(Path(tmp))
            real_open = Path.open

            def deny(self_path, *args, **kwargs):
                if self_path.name == "doc7.md":
                    raise PermissionError(errno.EACCES, "Permission denied", str(self_path))
                return real_open(self_path, *args, **kwargs)

            with mock.patch.object(Path, "open", deny):
                fresh, message = check_docs.check_freshness(folder)
            self.assertIsNone(fresh, message)
            self.assertIn("doc7.md", message)
            self.assertIn("无法读取文档", message)

    def test_io_error_while_reading_a_page_is_not_reported_as_fresh(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = self._cache(Path(tmp))
            real_open = Path.open

            def fail(self_path, *args, **kwargs):
                if self_path.name == "doc2.md":
                    raise OSError(errno.EIO, "Input/output error", str(self_path))
                return real_open(self_path, *args, **kwargs)

            with mock.patch.object(Path, "open", fail):
                fresh, message = check_docs.check_freshness(folder)
            self.assertIsNot(fresh, True, message)
            self.assertIn("doc2.md", message)

    def test_non_utf8_page_among_extra_pages_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = self._cache(Path(tmp), 15)
            (folder / "doc9.md").write_bytes(b"\x80\x81\x82")
            fresh, message = check_docs.check_freshness(folder)
            self.assertIsNone(fresh, message)
            self.assertIn("doc9.md", message)

    def test_all_readable_pages_keep_the_previous_fresh_result(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = self._cache(Path(tmp), 14)
            fresh, message = check_docs.check_freshness(folder)
            self.assertIs(fresh, True, message)


if __name__ == "__main__":
    unittest.main(verbosity=2)
