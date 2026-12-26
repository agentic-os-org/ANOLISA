"""Regression tests for default output directory resolution in crawl_docs.py.

When invoked without ``--output-dir``, ``crawl_docs.py`` is supposed to prefer
the user cache directory (``~/.cache/anolisa/skills/anolisa-guide/reference``).
Checking ``os.access(cache_dir.parent, os.W_OK)`` returned False whenever the
intermediate ``~/.cache/anolisa/skills/anolisa-guide`` hierarchy had not yet
been created, causing fresh installations to fall through to the skill's
bundled ``reference/`` directory. Conversely, checking ``cache_dir.exists()``
alone selected read-only directories or non-directory paths instead of falling
back.
"""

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

# Avoid writing .pyc files into tracked skill directories (keeps raw packaging tests clean).
sys.dont_write_bytecode = True

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "others"
    / "anolisa-guide"
    / "scripts"
    / "crawl_docs.py"
)


def _stub_modules() -> dict[str, types.ModuleType]:
    stubs: dict[str, types.ModuleType] = {}
    for mod_name in ("requests", "bs4", "markdownify"):
        if mod_name in sys.modules:
            continue
        try:
            __import__(mod_name)
            continue
        except ImportError:
            pass
        mod = types.ModuleType(mod_name)
        if mod_name == "bs4":
            mod.BeautifulSoup = lambda *_a, **_kw: None
        elif mod_name == "markdownify":
            mod.markdownify = lambda text, **_kw: text
        stubs[mod_name] = mod
    return stubs


def _load_crawl_docs():
    with mock.patch.dict(sys.modules, _stub_modules()):
        spec = importlib.util.spec_from_file_location(
            "anolisa_crawl_docs_output_dir_under_test", SCRIPT
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module


class CrawlDocsDefaultOutputDirTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.crawl_docs = _load_crawl_docs()

    def _run_main_capturing_dir(self, home_dir: Path) -> Path:
        captured: list[Path] = []

        def _fake_crawl(ref_dir: Path):
            captured.append(Path(ref_dir))
            return {"total_docs": 1, "success_count": 1, "failed_count": 0, "results": []}

        with (
            mock.patch.object(Path, "home", return_value=home_dir),
            mock.patch.object(self.crawl_docs, "crawl_all_docs", side_effect=_fake_crawl),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            rc = self.crawl_docs.main([])

        self.assertEqual(rc, 0)
        self.assertEqual(len(captured), 1)
        return captured[0]

    def test_fresh_home_without_cache_hierarchy_uses_user_cache_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            expected = home / ".cache" / "anolisa" / "skills" / "anolisa-guide" / "reference"
            self.assertFalse(expected.parent.exists())

            selected = self._run_main_capturing_dir(home)

            self.assertEqual(selected, expected)
            self.assertTrue(expected.is_dir())

    def test_existing_writable_cache_dir_is_selected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            expected = home / ".cache" / "anolisa" / "skills" / "anolisa-guide" / "reference"
            expected.mkdir(parents=True)

            selected = self._run_main_capturing_dir(home)

            self.assertEqual(selected, expected)

    def test_non_directory_cache_path_falls_back_instead_of_selecting_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            cache_dir = home / ".cache" / "anolisa" / "skills" / "anolisa-guide" / "reference"
            cache_dir.parent.mkdir(parents=True)
            cache_dir.write_text("not a directory", encoding="utf-8")

            static_dir = root / "static-reference"
            static_dir.mkdir()
            script_dir = root / "skill" / "scripts"

            selected = self.crawl_docs._resolve_default_output_dir(
                cache_dir=cache_dir,
                static_dir=static_dir,
                script_dir=script_dir,
            )
            self.assertEqual(selected, static_dir)

    def test_non_directory_ancestor_falls_back_to_script_reference(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            blocker = home / ".cache" / "anolisa"
            blocker.parent.mkdir(parents=True)
            blocker.write_text("blocking file", encoding="utf-8")
            cache_dir = blocker / "skills" / "anolisa-guide" / "reference"

            missing_static = root / "missing-static"
            script_dir = root / "skill" / "scripts"

            selected = self.crawl_docs._resolve_default_output_dir(
                cache_dir=cache_dir,
                static_dir=missing_static,
                script_dir=script_dir,
            )
            self.assertEqual(selected, script_dir.parent / "reference")

    @unittest.skipUnless(
        os.name == "posix" and hasattr(os, "geteuid") and os.geteuid() != 0,
        "Requires non-root POSIX permissions",
    )
    def test_readonly_cache_dir_or_ancestor_falls_back(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            static_dir = root / "static-reference"
            static_dir.mkdir()
            script_dir = root / "skill" / "scripts"

            # Case 1: existing read-only cache_dir
            ro_cache = root / "ro-home" / ".cache" / "anolisa" / "skills" / "anolisa-guide" / "reference"
            ro_cache.mkdir(parents=True)
            ro_cache.chmod(0o555)
            try:
                selected = self.crawl_docs._resolve_default_output_dir(
                    cache_dir=ro_cache,
                    static_dir=static_dir,
                    script_dir=script_dir,
                )
                self.assertEqual(selected, static_dir)
            finally:
                ro_cache.chmod(0o755)

            # Case 2: missing cache_dir under read-only ancestor
            ro_parent = root / "ro-ancestor"
            ro_parent.mkdir()
            ro_parent.chmod(0o555)
            try:
                nested = ro_parent / ".cache" / "anolisa" / "skills" / "anolisa-guide" / "reference"
                selected = self.crawl_docs._resolve_default_output_dir(
                    cache_dir=nested,
                    static_dir=static_dir,
                    script_dir=script_dir,
                )
                self.assertEqual(selected, static_dir)
            finally:
                ro_parent.chmod(0o755)

    @unittest.skipUnless(os.name == "posix", "Requires POSIX symlinks")
    def test_dangling_symlink_in_cache_path_falls_back(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            static_dir = root / "static-reference"
            static_dir.mkdir()
            script_dir = root / "skill" / "scripts"

            link_parent = root / "home" / ".cache"
            link_parent.mkdir(parents=True)
            dangling = link_parent / "anolisa"
            dangling.symlink_to(root / "does-not-exist")
            cache_dir = dangling / "skills" / "anolisa-guide" / "reference"

            selected = self.crawl_docs._resolve_default_output_dir(
                cache_dir=cache_dir,
                static_dir=static_dir,
                script_dir=script_dir,
            )
            self.assertEqual(selected, static_dir)

    @unittest.skipUnless(os.name == "posix", "Requires POSIX symlinks")
    def test_existing_symlink_cache_ancestor_falls_back(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            static_dir = root / "static-reference"
            static_dir.mkdir()
            script_dir = root / "skill" / "scripts"

            external_target = root / "external-target"
            (external_target / "skills" / "anolisa-guide" / "reference").mkdir(parents=True)

            link_parent = root / "home" / ".cache"
            link_parent.mkdir(parents=True)
            linked = link_parent / "anolisa"
            linked.symlink_to(external_target)
            cache_dir = linked / "skills" / "anolisa-guide" / "reference"

            selected = self.crawl_docs._resolve_default_output_dir(
                cache_dir=cache_dir,
                static_dir=static_dir,
                script_dir=script_dir,
            )
            self.assertEqual(selected, static_dir)

    @unittest.skipUnless(os.name == "posix", "Requires POSIX symlinks")
    def test_existing_symlink_leaf_cache_dir_falls_back(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            static_dir = root / "static-reference"
            static_dir.mkdir()
            script_dir = root / "skill" / "scripts"

            external_target = root / "external-reference"
            external_target.mkdir()

            cache_parent = root / "home" / ".cache" / "anolisa" / "skills" / "anolisa-guide"
            cache_parent.mkdir(parents=True)
            cache_dir = cache_parent / "reference"
            cache_dir.symlink_to(external_target)

            selected = self.crawl_docs._resolve_default_output_dir(
                cache_dir=cache_dir,
                static_dir=static_dir,
                script_dir=script_dir,
            )
            self.assertEqual(selected, static_dir)

    @unittest.skipUnless(os.name == "posix", "Requires POSIX symlinks")
    def test_write_text_atomic_rejects_symlink_output_path(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target = root / "victim.md"
            target.write_text("original", encoding="utf-8")
            link = root / "faq.md"
            link.symlink_to(target)

            with self.assertRaises(OSError):
                self.crawl_docs._write_text_atomic(link, "overwritten")

            self.assertTrue(link.is_symlink())
            self.assertEqual(target.read_text(encoding="utf-8"), "original")

    @unittest.skipUnless(os.name == "posix", "Requires POSIX symlinks")
    def test_symlink_static_dir_falls_back_to_script_reference(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            external_target = root / "external-reference"
            external_target.mkdir()
            static_dir = root / "static-reference"
            static_dir.symlink_to(external_target)
            script_dir = root / "skill" / "scripts"
            cache_dir = root / "blocked-cache"
            cache_dir.write_text("not a directory", encoding="utf-8")

            selected = self.crawl_docs._resolve_default_output_dir(
                cache_dir=cache_dir,
                static_dir=static_dir,
                script_dir=script_dir,
            )
            self.assertEqual(selected, script_dir.parent / "reference")


    def test_main_returns_nonzero_when_summary_reports_summary_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            expected = home / ".cache" / "anolisa" / "skills" / "anolisa-guide" / "reference"
            fake_summary = {
                "total_docs": 1,
                "success_count": 1,
                "failed_count": 0,
                "summary_error": "Cannot save crawl_summary.json: Permission denied",
                "results": [],
            }
            with (
                mock.patch.object(Path, "home", return_value=home),
                mock.patch.object(self.crawl_docs, "crawl_all_docs", return_value=fake_summary),
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                rc = self.crawl_docs.main([])
            self.assertEqual(rc, 1, "main() must return 1 when summary_error is truthy despite failed_count == 0")
            self.assertTrue(expected.is_dir())

    def test_explicit_blank_or_nul_output_dir_never_falls_back_to_default_cache(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            home, workdir = root / "home", root / "work"
            home.mkdir(); workdir.mkdir()
            default_cache = home / ".cache" / "anolisa" / "skills" / "anolisa-guide" / "reference"
            old_cwd = os.getcwd()
            try:
                os.chdir(workdir)
                for bad_value in ("", "   ", "\t\n", "bad\x00dir"):
                    stderr = io.StringIO()
                    with self.subTest(output_dir=repr(bad_value)):
                        with mock.patch.object(Path, "home", return_value=home), mock.patch.object(self.crawl_docs, "crawl_all_docs") as crawl_mock, contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr):
                            rc = self.crawl_docs.main(["--output-dir", bad_value])
                        self.assertEqual(rc, 1, f"main() must reject invalid --output-dir={bad_value!r}")
                        self.assertIn("--output-dir", stderr.getvalue())
                        crawl_mock.assert_not_called()
                        self.assertFalse(default_cache.exists(), "invalid --output-dir must not create default cache dir")
                        self.assertEqual(list(workdir.iterdir()), [], "invalid --output-dir must not create dirs in cwd")
            finally:
                os.chdir(old_cwd)


if __name__ == "__main__":
    unittest.main()
