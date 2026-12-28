# SPDX-License-Identifier: Apache-2.0
"""Regression tests for guide cache parent symlink/junction rejection."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "others/anolisa-guide/scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import check_docs
import setup_env


def _load_crawl_docs():
    stubs = {}
    for name in ("markdownify", "requests", "bs4"):
        mod = types.ModuleType(name)
        if name == "markdownify":
            mod.MarkdownConverter = object
        if name == "bs4":
            mod.BeautifulSoup = object
        stubs[name] = mod
    with mock.patch.dict(sys.modules, stubs):
        spec = importlib.util.spec_from_file_location("crawl_docs_cache_parent_test", SCRIPTS / "crawl_docs.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


class GuideCacheParentLinkTests(unittest.TestCase):
    def test_cache_parent_symlink_rejected_by_check_docs_and_setup_env(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            target = root / "target"
            home.mkdir()
            target.mkdir()
            (home / ".cache").symlink_to(target)
            base = home / ".cache" / "anolisa"
            cache = base / "skills" / "anolisa-guide" / "reference"
            self.assertTrue(check_docs._has_unsafe_cache_path(cache, base))
            self.assertTrue(setup_env._has_unsafe_cache_path(cache, base))
            static = root / "static"
            static.mkdir()
            (static / "index.md").write_text("# Static\n", encoding="utf-8")
            out = io.StringIO()
            with (
                mock.patch.object(check_docs, "USER_CACHE_DIR", base),
                mock.patch.object(check_docs, "CACHE_DIR", cache),
                mock.patch.object(check_docs, "STATIC_DIR", static),
                mock.patch.object(check_docs, "run_crawl") as crawl_mock,
                contextlib.redirect_stdout(out),
            ):
                rc = check_docs.main()
            self.assertEqual(rc, 0, out.getvalue())
            self.assertEqual(out.getvalue().strip().splitlines()[-1], str(static))
            crawl_mock.assert_not_called()
            self.assertEqual(list(target.iterdir()), [])

    def test_crawl_docs_rejects_junction_cache_component(self) -> None:
        crawler = _load_crawl_docs()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            home.mkdir()
            cache = home / ".cache" / "anolisa" / "skills" / "anolisa-guide" / "reference"
            with mock.patch.object(Path, "is_junction", return_value=True, create=True):
                self.assertTrue(crawler._has_symlink_component(cache, stop_at=home))
                self.assertFalse(crawler._can_write_or_create_dir(cache, stop_at=home))


if __name__ == "__main__":
    unittest.main()
