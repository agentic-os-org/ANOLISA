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

    def test_setup_env_main_rejects_symlinked_cache_before_mkdir_or_lock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            target = root / "target"
            home.mkdir()
            target.mkdir()
            (home / ".cache").symlink_to(target)
            base = home / ".cache" / "anolisa"
            cache = base / "skills" / "anolisa-guide" / "reference"
            venv = base / ".venv"
            for argv in (["--force"], []):
                out, err = io.StringIO(), io.StringIO()
                with (
                    mock.patch.object(setup_env, "USER_CACHE_DIR", base),
                    mock.patch.object(setup_env, "CACHE_DIR", cache),
                    mock.patch.object(setup_env, "VENV_DIR", venv),
                    mock.patch.object(setup_env, "acquire_dir_lock", return_value=(-1, False)) as lock_mock,
                    mock.patch.object(setup_env.subprocess, "run") as run_mock,
                    contextlib.redirect_stdout(out),
                    contextlib.redirect_stderr(err),
                ):
                    with self.assertRaises(SystemExit) as ctx:
                        setup_env.main(argv)
                self.assertEqual(ctx.exception.code, 1, err.getvalue())
                self.assertIn("缓存路径不安全", err.getvalue())
                self.assertEqual(list(target.iterdir()), [])
                lock_mock.assert_not_called()
                run_mock.assert_not_called()

    def test_setup_env_check_and_reuse_reject_symlinked_cache_venv(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            target = root / "target"
            home.mkdir()
            target.mkdir()
            (home / ".cache").symlink_to(target)
            base = home / ".cache" / "anolisa"
            cache = base / "skills" / "anolisa-guide" / "reference"
            venv = base / ".venv"
            (target / "anolisa" / ".venv" / "bin").mkdir(parents=True)
            (target / "anolisa" / ".venv" / "bin" / "python").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            (target / "anolisa" / ".venv" / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
            before = sorted(p.relative_to(target) for p in target.rglob("*"))
            with (
                mock.patch.object(setup_env, "USER_CACHE_DIR", base),
                mock.patch.object(setup_env, "CACHE_DIR", cache),
                mock.patch.object(setup_env, "VENV_DIR", venv),
                mock.patch.object(setup_env, "acquire_dir_lock", return_value=(-1, False)) as lock_mock,
                mock.patch.object(setup_env.subprocess, "run", return_value=types.SimpleNamespace(returncode=0)) as run_mock,
            ):
                self.assertFalse(setup_env.check_venv())
                out = io.StringIO()
                with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
                    setup_env.main(["--check"])
                self.assertEqual(ctx.exception.code, 1)
                self.assertEqual(out.getvalue().strip(), "NOT_READY")
                err = io.StringIO()
                with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
                    setup_env.main([])
                self.assertEqual(ctx.exception.code, 1)
                self.assertIn("缓存路径不安全", err.getvalue())
                lock_mock.assert_not_called()
                run_mock.assert_not_called()
            self.assertEqual(sorted(p.relative_to(target) for p in target.rglob("*")), before)

    def test_crawl_docs_rejects_junction_cache_component(self) -> None:
        crawler = _load_crawl_docs()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            home.mkdir()
            cache = home / ".cache" / "anolisa" / "skills" / "anolisa-guide" / "reference"
            static = root / "static"
            static.mkdir()
            script = root / "script"
            script.mkdir()

            def fake_is_junction(path):
                return path == home / ".cache"

            with mock.patch.object(Path, "is_junction", fake_is_junction, create=True):
                self.assertTrue(crawler._has_symlink_component(cache, stop_at=home))
                self.assertFalse(crawler._can_write_or_create_dir(cache, stop_at=home))
                self.assertEqual(
                    crawler._resolve_default_output_dir(cache_dir=cache, static_dir=static, script_dir=script),
                    static,
                )
                normal_home = root / "normal-home"
                (normal_home / ".cache").mkdir(parents=True)
                normal_cache = normal_home / ".cache" / "anolisa" / "skills" / "anolisa-guide" / "reference"
                self.assertFalse(crawler._has_symlink_component(normal_cache, stop_at=normal_home))
                self.assertTrue(crawler._can_write_or_create_dir(normal_cache, stop_at=normal_home))
                self.assertEqual(
                    crawler._resolve_default_output_dir(cache_dir=normal_cache, static_dir=static, script_dir=script),
                    normal_cache,
                )

    def test_crawl_docs_nt_reparse_tag_branch(self) -> None:
        crawler = _load_crawl_docs()
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "junction"
            target.mkdir()
            real_lstat = os.lstat

            def fake_lstat(path, tag):
                if os.fspath(path) == os.fspath(target):
                    real = real_lstat(target)
                    return types.SimpleNamespace(st_mode=real.st_mode, st_reparse_tag=tag)
                return real_lstat(path)

            for tag, expected in ((crawler._JUNCTION_REPARSE_TAG, True), (0, False)):
                with (
                    mock.patch.object(Path, "is_junction", None, create=True),
                    mock.patch.object(crawler.os, "name", "nt"),
                    mock.patch.object(crawler.os, "lstat", side_effect=lambda path, t=tag: fake_lstat(path, t)),
                ):
                    self.assertIs(crawler._is_link_or_junction(target), expected)


if __name__ == "__main__":
    unittest.main()
