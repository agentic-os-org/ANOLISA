#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Regression tests for symlink checks in anolisa-guide/scripts/check_docs.py."""

import io
import os
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest import mock

# Prevent __pycache__ creation in tracked skill directories during test discovery.
sys.dont_write_bytecode = True

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "others" / "anolisa-guide" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import check_docs


def _write_fresh_pages(directory: Path, count: int = 2) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now()
    for name in check_docs.REQUIRED_DOC_NAMES[:count]:
        (directory / f"{name}.md").write_text(
            f"# {name}\n\n**爬取时间**: {stamp:%Y-%m-%d %H:%M:%S}\n",
            encoding="utf-8",
        )


class TestCheckDocsSymlinkSafety(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name)

    def test_check_venv_rejects_symlink_venv_dir(self) -> None:
        real_venv = self.root / "external-venv"
        bin_dir = real_venv / "bin"
        bin_dir.mkdir(parents=True)
        py = bin_dir / "python"
        py.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        py.chmod(py.stat().st_mode | stat.S_IXUSR)

        link_venv = self.root / "venv-link"
        link_venv.symlink_to(real_venv)

        with (
            mock.patch.object(check_docs, "VENV_DIR", link_venv),
            mock.patch.object(check_docs.subprocess, "run") as run_mock,
        ):
            self.assertFalse(check_docs.check_venv())
            run_mock.assert_not_called()

    def test_check_venv_accepts_real_venv_dir(self) -> None:
        real_venv = self.root / "real-venv"
        bin_dir = real_venv / "bin"
        bin_dir.mkdir(parents=True)
        py = bin_dir / "python"
        py.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        py.chmod(py.stat().st_mode | stat.S_IXUSR)

        with (
            mock.patch.object(check_docs, "VENV_DIR", real_venv),
            mock.patch.object(
                check_docs.subprocess,
                "run",
                return_value=mock.Mock(returncode=0),
            ) as run_mock,
        ):
            self.assertTrue(check_docs.check_venv())
            run_mock.assert_called_once()

    def test_main_rejects_symlink_cache_dir_and_falls_back_to_static(self) -> None:
        external_dir = self.root / "external-cache"
        _write_fresh_pages(external_dir)
        cache_link = self.root / "cache-link"
        cache_link.symlink_to(external_dir)

        static_dir = self.root / "static"
        static_dir.mkdir()
        (static_dir / "index.md").write_text("# Static\n", encoding="utf-8")

        out = io.StringIO()
        with (
            mock.patch.object(check_docs, "CACHE_DIR", cache_link),
            mock.patch.object(check_docs, "STATIC_DIR", static_dir),
            mock.patch.object(check_docs, "run_crawl") as crawl_mock,
            redirect_stdout(out),
        ):
            rc = check_docs.main()

        self.assertEqual(rc, 0, out.getvalue())
        self.assertEqual(out.getvalue().strip().splitlines()[-1], str(static_dir))
        crawl_mock.assert_not_called()

    def test_main_rejects_symlink_cache_dir_without_static_fails(self) -> None:
        external_dir = self.root / "external-cache"
        _write_fresh_pages(external_dir)
        cache_link = self.root / "cache-link"
        cache_link.symlink_to(external_dir)

        missing_static = self.root / "missing-static"
        out = io.StringIO()
        with (
            mock.patch.object(check_docs, "CACHE_DIR", cache_link),
            mock.patch.object(check_docs, "STATIC_DIR", missing_static),
            mock.patch.object(check_docs, "run_crawl") as crawl_mock,
            redirect_stdout(out),
        ):
            rc = check_docs.main()

        self.assertEqual(rc, 1, out.getvalue())
        crawl_mock.assert_not_called()

    def test_check_venv_rejects_symlink_parent_dir(self) -> None:
        external_parent = self.root / "external-parent"
        bin_dir = external_parent / ".venv" / "bin"
        bin_dir.mkdir(parents=True)
        py = bin_dir / "python"
        py.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        py.chmod(py.stat().st_mode | stat.S_IXUSR)

        parent_link = self.root / "parent-link"
        parent_link.symlink_to(external_parent)

        with (
            mock.patch.object(check_docs, "VENV_DIR", parent_link / ".venv"),
            mock.patch.object(check_docs.subprocess, "run") as run_mock,
        ):
            self.assertFalse(check_docs.check_venv())
            run_mock.assert_not_called()

    def test_main_rejects_symlink_cache_ancestor_and_falls_back_to_static(self) -> None:
        base_dir = self.root / "anolisa"
        base_dir.mkdir()
        external_skills = self.root / "external-skills"
        _write_fresh_pages(external_skills / "anolisa-guide" / "reference", count=len(check_docs.REQUIRED_DOC_NAMES))
        (base_dir / "skills").symlink_to(external_skills)
        cache_dir = base_dir / "skills" / "anolisa-guide" / "reference"

        static_dir = self.root / "static"
        static_dir.mkdir()
        (static_dir / "index.md").write_text("# Static\n", encoding="utf-8")

        out = io.StringIO()
        with (
            mock.patch.object(check_docs, "USER_CACHE_DIR", base_dir),
            mock.patch.object(check_docs, "CACHE_DIR", cache_dir),
            mock.patch.object(check_docs, "STATIC_DIR", static_dir),
            mock.patch.object(check_docs, "run_crawl") as crawl_mock,
            redirect_stdout(out),
        ):
            rc = check_docs.main()

        self.assertEqual(rc, 0, out.getvalue())
        self.assertEqual(out.getvalue().strip().splitlines()[-1], str(static_dir))
        crawl_mock.assert_not_called()

    def test_has_symlink_cache_path_and_check_venv_handle_stat_permission_error(self) -> None:
        base_dir, venv_dir = self.root / "anolisa", self.root / "locked-parent" / ".venv"
        cache_dir, real_is_symlink = base_dir / "skills" / "anolisa-guide" / "reference", Path.is_symlink

        def deny_stat(path_obj: Path) -> bool:
            if path_obj in (base_dir / "skills", venv_dir.parent):
                raise PermissionError(13, "Permission denied", str(path_obj))
            return real_is_symlink(path_obj)

        with mock.patch.object(check_docs, "VENV_DIR", venv_dir), mock.patch.object(Path, "is_symlink", deny_stat), mock.patch.object(check_docs.subprocess, "run") as run_mock:
            self.assertTrue(check_docs._has_symlink_cache_path(cache_dir, base_dir))
            self.assertFalse(check_docs.check_venv())
            run_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
