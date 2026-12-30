#!/usr/bin/env python3
"""Regression tests: Skill CLIs must reject abbreviated long options.

argparse accepts unambiguous long-option prefixes by default, so undocumented
forms such as ``--wri`` (for ``--write``), ``--source`` (for ``--source-dir``),
``--lay`` (for ``--layout``) or ``--out`` (for ``--output-dir``) silently
selected options that were never documented. Only the exact documented
spellings may be accepted.
"""

from __future__ import annotations

import importlib.util
import io
import subprocess
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock
from unittest.mock import patch

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parents[1]
PACKAGING = ROOT / "packaging"
PACKAGE_SCRIPT = PACKAGING / "raw" / "package.py"
RELEASE_CATALOG_SCRIPT = PACKAGING / "release_catalog.py"
CRAWL_DOCS_SCRIPT = ROOT / "others" / "anolisa-guide" / "scripts" / "crawl_docs.py"


class _Reached(Exception):
    """Raised when a CLI gets past argument parsing."""


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _load_cosh_manifests():
    with patch.object(sys, "path", [str(PACKAGING), *sys.path]):
        return _load_module("cosh_manifests_abbrev_under_test", PACKAGING / "cosh_manifests.py")


def _build_crawl_stubs():
    stubs = {}
    for mod_name, attrs in (
        ("requests", {"HTTPError": RuntimeError, "get": None}),
        ("bs4", {"BeautifulSoup": lambda *_args, **_kwargs: None}),
        ("markdownify", {"markdownify": lambda text, **_kwargs: text}),
    ):
        if mod_name not in sys.modules:
            try:
                __import__(mod_name)
            except ImportError:
                module = types.ModuleType(mod_name)
                module.__dict__.update(attrs)
                stubs[mod_name] = module
    return stubs


class CoshManifestsAbbreviatedOptionsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load_cosh_manifests()

    def test_abbreviated_write_is_rejected(self) -> None:
        for option in ("--w", "--wr", "--wri", "--writ"):
            with self.subTest(option=option):
                stderr = io.StringIO()
                with patch.object(sys, "argv", ["cosh_manifests.py", option]), \
                        patch.object(self.mod, "sync_manifests", side_effect=_Reached), \
                        redirect_stderr(stderr):
                    with self.assertRaises(SystemExit) as caught:
                        self.mod.main()
                self.assertEqual(caught.exception.code, 2)
                self.assertIn("unrecognized arguments", stderr.getvalue())
                self.assertIn(option, stderr.getvalue())

    def test_documented_write_still_parses(self) -> None:
        with patch.object(sys, "argv", ["cosh_manifests.py", "--write"]), \
                patch.object(self.mod, "sync_manifests", side_effect=_Reached) as sync:
            with self.assertRaises(_Reached):
                self.mod.main()
        sync.assert_called_once()
        self.assertTrue(sync.call_args.kwargs["write"])

    def test_no_arguments_still_verifies(self) -> None:
        with patch.object(sys, "argv", ["cosh_manifests.py"]), \
                patch.object(self.mod, "sync_manifests", side_effect=_Reached) as sync:
            with self.assertRaises(_Reached):
                self.mod.main()
        self.assertFalse(sync.call_args.kwargs["write"])


class RawPackageAbbreviatedOptionsTest(unittest.TestCase):
    def run_package(self, *arguments: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(PACKAGE_SCRIPT), *arguments],
            capture_output=True,
            text=True,
            timeout=60,
        )

    def test_abbreviated_options_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source"
            output = Path(directory) / "output"
            source.mkdir()
            cases = (
                (("--source",), ("--source-dir",)),
                (("--output",), ("--output-dir",)),
                (("--ver",), ("--version",)),
                (("--target",), ("--target-arch",)),
                (("--ep",), ("--epoch",)),
            )
            documented_arguments = {
                "--source-dir": str(source),
                "--output-dir": str(output),
                "--version": "0.1.0",
                "--target-arch": "x86_64",
                "--epoch": "1",
            }
            for abbreviation, documented in cases:
                with self.subTest(option=abbreviation[0]):
                    arguments = dict(documented_arguments)
                    arguments[abbreviation[0]] = arguments[documented[0]]
                    argv = [item for pair in arguments.items() for item in pair]
                    result = self.run_package(*argv)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn("unrecognized arguments", result.stderr)
                    self.assertIn(abbreviation[0], result.stderr)

    def test_documented_options_still_parse(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source"
            output = Path(directory) / "output"
            source.mkdir()
            result = self.run_package(
                "--source-dir", str(source),
                "--output-dir", str(output),
                "--version", "0.1.0",
                "--target-arch", "x86_64",
                "--epoch", "1",
            )
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertNotIn("unrecognized arguments", result.stderr)
            self.assertIn("ERROR:", result.stderr)


class ReleaseCatalogAbbreviatedOptionsTest(unittest.TestCase):
    def run_catalog(self, *arguments: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(RELEASE_CATALOG_SCRIPT), *arguments],
            capture_output=True,
            text=True,
            timeout=60,
        )

    def test_abbreviated_layout_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source"
            destination = Path(directory) / "destination"
            source.mkdir()
            for option in ("--lay", "--layo", "--layou"):
                with self.subTest(option=option):
                    result = self.run_catalog(
                        "stage", "--layout", "source", option, "source",
                        str(source), str(destination),
                    )
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn("unrecognized arguments", result.stderr)
                    self.assertIn(option, result.stderr)

    def test_documented_layout_still_parses(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source"
            destination = Path(directory) / "destination"
            source.mkdir()
            result = self.run_catalog(
                "stage", "--layout", "source", str(source), str(destination)
            )
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertNotIn("unrecognized arguments", result.stderr)
            self.assertIn("os-skills release catalog", result.stderr)


class CrawlDocsAbbreviatedOptionsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        with mock.patch.dict(sys.modules, _build_crawl_stubs()):
            cls.mod = _load_module("crawl_docs_abbrev_under_test", CRAWL_DOCS_SCRIPT)

    def test_abbreviated_output_dir_is_rejected(self) -> None:
        for option in ("--out", "--output", "--output-d"):
            with self.subTest(option=option):
                stderr = io.StringIO()
                with patch.object(self.mod, "_load_crawl_dependencies", side_effect=_Reached), \
                        redirect_stderr(stderr):
                    with self.assertRaises(SystemExit) as caught:
                        self.mod.main([option, "/tmp/abbreviated"])
                self.assertEqual(caught.exception.code, 2)
                self.assertIn("unrecognized arguments", stderr.getvalue())
                self.assertIn(option, stderr.getvalue())

    def test_documented_output_dir_still_parses(self) -> None:
        with patch.object(self.mod, "_load_crawl_dependencies", side_effect=_Reached):
            with self.assertRaises(_Reached):
                self.mod.main(["--output-dir", "/tmp/documented"])

    def test_no_arguments_still_parses(self) -> None:
        with patch.object(self.mod, "_load_crawl_dependencies", side_effect=_Reached):
            with self.assertRaises(_Reached):
                self.mod.main([])


if __name__ == "__main__":
    unittest.main()
