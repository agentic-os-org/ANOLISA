#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for Windows junction rejection in kernel-dev validate-docs.py."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "devops"
    / "kernel-dev"
    / "scripts"
    / "validate-docs.py"
)


def load_validator():
    spec = importlib.util.spec_from_file_location("kernel_dev_validate_docs_junction", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class KernelDevValidateDocsJunctionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not SCRIPT.is_file():
            raise unittest.SkipTest("missing script: %s" % SCRIPT)
        cls.validator = load_validator()

    def write_valid_docs(self, docs: Path) -> None:
        for name, required in self.validator.REQUIRED.items():
            (docs / name).write_text("\n".join(required), encoding="utf-8")

    def junction_or_skip(self, target: Path, link: Path) -> None:
        if os.name != "nt":
            self.skipTest("NTFS junctions are only available on Windows")
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if result.returncode != 0:
            self.skipTest("cannot create junction: %s" % (result.stdout + result.stderr))

    def test_is_junction_detects_path_junction(self) -> None:
        path = Path("docs")
        with patch.object(Path, "is_junction", create=True, return_value=True):
            self.assertTrue(self.validator._is_junction(path))
        with (
            patch.object(Path, "is_junction", create=True, return_value=False),
            patch.object(os, "lstat", side_effect=OSError("denied")),
        ):
            self.assertFalse(self.validator._is_junction(path))

    def test_is_junction_falls_back_to_reparse_tag(self) -> None:
        class FakePath:
            pass

        st = types.SimpleNamespace(st_reparse_tag=self.validator._JUNCTION_REPARSE_TAG)
        with patch.object(self.validator.os, "name", "nt"):
            self.assertTrue(self.validator._is_junction(FakePath(), st))
        with patch.object(self.validator.os, "name", "posix"):
            self.assertFalse(self.validator._is_junction(FakePath(), st))

    def test_junction_docs_directory_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            docs = root / "docs"
            docs.mkdir()
            self.write_valid_docs(docs)
            link = root / "docs-link"
            self.junction_or_skip(docs, link)
            errors = self.validator.validate(link)
        self.assertEqual(errors, ["docs directory: symlink not allowed"])

    def test_junction_document_entry_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            docs = root / "docs"
            docs.mkdir()
            self.write_valid_docs(docs)
            target = root / "target-dir"
            target.mkdir()
            (docs / "troubleshooting.md").unlink()
            self.junction_or_skip(target, docs / "troubleshooting.md")
            errors = self.validator.validate(docs)
        self.assertIn("troubleshooting.md: symlink not allowed", errors)

    def test_validate_rejects_mocked_junction_docs_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            docs = Path(tmp)
            self.write_valid_docs(docs)
            with patch.object(
                self.validator,
                "_is_junction",
                side_effect=lambda path, st=None: Path(path) == docs,
            ):
                errors = self.validator.validate(docs)
        self.assertEqual(errors, ["docs directory: symlink not allowed"])

    def test_check_file_rejects_mocked_junction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "troubleshooting.md"
            path.write_text("content\n", encoding="utf-8")
            with patch.object(
                self.validator,
                "_is_junction",
                side_effect=lambda candidate, st=None: Path(candidate) == path,
            ):
                errors = self.validator.check_file(path, (), ())
        self.assertEqual(errors, ["troubleshooting.md: symlink not allowed"])


if __name__ == "__main__":
    unittest.main()
