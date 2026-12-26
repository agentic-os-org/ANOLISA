#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Regression tests for symlink checks in anolisa-guide/scripts/check_docs.py."""

import io
import os
import stat
import subprocess
import sys
import tempfile
import types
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


def _create_junction(test_case: unittest.TestCase, link_path: Path, target: Path) -> None:
    if os.name != "nt":
        test_case.skipTest("Windows junctions only")
    try:
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_path), str(target)],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        test_case.skipTest(f"mklink /J unavailable: {exc}")
    if proc.returncode != 0:
        test_case.skipTest(f"mklink /J unavailable: {proc.stderr}")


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


class TestCheckDocsJunctionSafety(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name)

    def test_check_freshness_rejects_junction_directory(self) -> None:
        target = self.root / "real-cache"
        _write_fresh_pages(target, count=13)
        junction = self.root / "cache-junction"
        _create_junction(self, junction, target)

        fresh, message = check_docs.check_freshness(junction)

        self.assertIsNone(fresh, message)
        self.assertIn("联接点", message)

    def test_main_rejects_junction_cache_and_falls_back_to_static(self) -> None:
        target = self.root / "real-cache"
        _write_fresh_pages(target, count=13)
        cache_link = self.root / "cache-junction"
        _create_junction(self, cache_link, target)

        static_dir = self.root / "static"
        static_dir.mkdir()
        (static_dir / "index.md").write_text("# Static\n", encoding="utf-8")

        out = io.StringIO()
        with (
            mock.patch.object(check_docs, "USER_CACHE_DIR", self.root),
            mock.patch.object(check_docs, "CACHE_DIR", cache_link),
            mock.patch.object(check_docs, "STATIC_DIR", static_dir),
            mock.patch.object(check_docs, "run_crawl") as crawl_mock,
            redirect_stdout(out),
        ):
            rc = check_docs.main()

        self.assertEqual(rc, 0, out.getvalue())
        self.assertIn("[兜底] 使用静态文档", out.getvalue())
        self.assertEqual(out.getvalue().strip().splitlines()[-1], str(static_dir))
        crawl_mock.assert_not_called()

    def test_main_rejects_junction_static_and_uses_cache(self) -> None:
        static_target = self.root / "real-static"
        _write_fresh_pages(static_target, count=13)
        static_link = self.root / "static-junction"
        _create_junction(self, static_link, static_target)

        cache_dir = self.root / "cache" / "reference"
        _write_fresh_pages(cache_dir, count=13)

        out = io.StringIO()
        with (
            mock.patch.object(check_docs, "USER_CACHE_DIR", self.root / "cache"),
            mock.patch.object(check_docs, "CACHE_DIR", cache_dir),
            mock.patch.object(check_docs, "STATIC_DIR", static_link),
            mock.patch.object(check_docs, "run_crawl") as crawl_mock,
            redirect_stdout(out),
        ):
            rc = check_docs.main()

        self.assertEqual(rc, 0, out.getvalue())
        self.assertIn("静态文档路径不能是联接点", out.getvalue())
        self.assertIn("[使用缓存]", out.getvalue())
        self.assertEqual(out.getvalue().strip().splitlines()[-1], str(cache_dir))
        crawl_mock.assert_not_called()

    def test_check_venv_rejects_junction_venv_dir(self) -> None:
        target = self.root / "real-venv"
        bin_dir = target / "bin"
        bin_dir.mkdir(parents=True)
        py = bin_dir / "python"
        py.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        py.chmod(py.stat().st_mode | stat.S_IXUSR)
        venv_link = self.root / "venv-junction"
        _create_junction(self, venv_link, target)

        with (
            mock.patch.object(check_docs, "VENV_DIR", venv_link),
            mock.patch.object(check_docs.subprocess, "run") as run_mock,
        ):
            self.assertFalse(check_docs.check_venv())
            run_mock.assert_not_called()

    def test_has_usable_static_fallback_rejects_junction_directory(self) -> None:
        target = self.root / "real-static"
        target.mkdir()
        (target / "guide.md").write_text("# Guide\n", encoding="utf-8")
        junction = self.root / "static-junction"
        _create_junction(self, junction, target)

        self.assertFalse(check_docs._has_usable_static_fallback(junction))

    def test_has_unsafe_cache_path_rejects_junction_ancestor(self) -> None:
        base_dir = self.root / "anolisa"
        base_dir.mkdir()
        external = self.root / "external-skills"
        external.mkdir()
        _create_junction(self, base_dir / "skills", external)
        cache_dir = base_dir / "skills" / "anolisa-guide" / "reference"

        self.assertTrue(check_docs._has_unsafe_cache_path(cache_dir, base_dir))

    def test_run_crawl_rejects_junction_cache_path(self) -> None:
        target = self.root / "real-cache"
        target.mkdir()
        junction = self.root / "cache-junction"
        _create_junction(self, junction, target)

        with (
            mock.patch.object(check_docs, "USER_CACHE_DIR", self.root),
            mock.patch.object(check_docs, "ensure_venv") as venv_mock,
            mock.patch.object(check_docs.subprocess, "run") as run_mock,
        ):
            self.assertFalse(check_docs.run_crawl(junction))
            venv_mock.assert_not_called()
            run_mock.assert_not_called()

    def test_check_docs_and_setup_env_agree_on_junction_cache(self) -> None:
        import setup_env

        target = self.root / "real-cache"
        target.mkdir()
        junction = self.root / "cache-junction"
        _create_junction(self, junction, target)

        self.assertTrue(check_docs._has_unsafe_cache_path(junction, self.root))
        self.assertTrue(setup_env._has_unsafe_cache_path(junction, self.root))

    def test_link_detection_falls_back_to_reparse_tag_without_is_junction(self) -> None:
        class FakePath:
            def is_symlink(self) -> bool:
                return False

        junction_stat = types.SimpleNamespace(
            st_reparse_tag=getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
        )
        with (
            mock.patch.object(check_docs.os, "name", "nt"),
            mock.patch.object(check_docs.os, "lstat", return_value=junction_stat),
        ):
            self.assertTrue(check_docs._is_link_or_junction(FakePath()))
        with (
            mock.patch.object(check_docs.os, "name", "nt"),
            mock.patch.object(
                check_docs.os, "lstat", return_value=types.SimpleNamespace(st_reparse_tag=0)
            ),
        ):
            self.assertFalse(check_docs._is_link_or_junction(FakePath()))


if __name__ == "__main__":
    unittest.main(verbosity=2)
