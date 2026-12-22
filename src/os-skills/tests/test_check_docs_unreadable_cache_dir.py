#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""An unreadable cache directory is not an empty cache.

pathlib.glob() swallows PermissionError, so a cache directory this process
cannot list was reported as "文档不完整（0/13）" and the installer then spent a
venv build before failing — instead of naming the unreadable path and falling
back to the static reference.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "others" / "anolisa-guide" / "scripts" / "check_docs.py"


def _load() -> object:
    spec = importlib.util.spec_from_file_location("check_docs_unreadable_cache", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@contextlib.contextmanager
def _capture_stdout():
    stream = io.StringIO()
    with contextlib.redirect_stdout(stream):
        yield stream


class UnreadableCacheDirTests(unittest.TestCase):
    def _fixture(self) -> tuple[Path, Path, Path]:
        directory = tempfile.TemporaryDirectory(prefix="check-docs-unreadable-")
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        static = root / "reference"
        static.mkdir()
        (static / "page.md").write_text("# page\n", encoding="utf-8")
        user_cache = root / "anolisa"
        cache = user_cache / "skills" / "anolisa-guide" / "reference"
        cache.mkdir(parents=True)
        return static, user_cache, cache

    def test_unreadable_cache_is_reported_and_no_work_is_started(self) -> None:
        static, user_cache, cache = self._fixture()
        module = _load()
        calls: list[str] = []
        real_scandir = os.scandir

        def failing_scandir(path, *args, **kwargs):
            if Path(os.fspath(path)) == cache:
                raise PermissionError(13, "Permission denied")
            return real_scandir(path, *args, **kwargs)

        with mock.patch.object(module, "STATIC_DIR", static), \
             mock.patch.object(module, "CACHE_DIR", cache), \
             mock.patch.object(module, "USER_CACHE_DIR", user_cache), \
             mock.patch.object(module.os, "scandir", failing_scandir), \
             mock.patch.object(module, "ensure_venv", new=mock.Mock(return_value=None)) as venv_mock, \
             mock.patch.object(module, "run_crawl", new=mock.Mock(return_value=True)) as crawl_mock, \
             _capture_stdout() as out:
            code = module.main([])
        printed = out.getvalue()
        self.assertEqual(code, 0, printed)
        self.assertIn("无法读取缓存目录", printed)
        self.assertNotIn("文档不完整（0/13）", printed, printed)
        venv_mock.assert_not_called()
        crawl_mock.assert_not_called()
        self.assertEqual(calls, [], f"no venv or crawl work may start: {calls}")
        self.assertIn("[兜底] 使用静态文档", printed)


if __name__ == "__main__":
    unittest.main()
