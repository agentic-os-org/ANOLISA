#!/usr/bin/env python3
"""Regression tests for permission errors in kernel-dev validate-docs.py."""

from __future__ import annotations

import importlib.util
import os
import tempfile
import unittest
from errno import EACCES
from pathlib import Path
from unittest import mock

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "devops"
    / "kernel-dev"
    / "scripts"
    / "validate-docs.py"
)


def load_validator():
    spec = importlib.util.spec_from_file_location("kernel_dev_validate_docs_permissions", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class KernelDevValidateDocsPermissionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not SCRIPT.is_file():
            raise unittest.SkipTest(f"missing script: {SCRIPT}")
        cls.validator = load_validator()

    @classmethod
    def write_valid_docs(cls, docs: Path) -> None:
        for name, required in cls.validator.REQUIRED.items():
            (docs / name).write_text("\n".join(required), encoding="utf-8")

    @unittest.skipIf(
        os.name != "posix" or (hasattr(os, "geteuid") and os.geteuid() == 0),
        "Requires non-root POSIX permissions",
    )
    def test_unreadable_docs_directory_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            docs = Path(tmp)
            self.write_valid_docs(docs)
            os.chmod(docs, 0o000)
            try:
                errors = self.validator.validate(docs)
            finally:
                os.chmod(docs, 0o755)
        self.assertEqual(errors, ["docs directory: not readable"])

    @unittest.skipIf(
        os.name != "posix" or (hasattr(os, "geteuid") and os.geteuid() == 0),
        "Requires non-root POSIX permissions",
    )
    def test_unsearchable_docs_directory_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            docs = Path(tmp)
            self.write_valid_docs(docs)
            os.chmod(docs, 0o400)
            try:
                errors = self.validator.validate(docs)
            finally:
                os.chmod(docs, 0o755)
        self.assertEqual(errors, ["docs directory: not readable"])

    def test_docs_directory_lstat_permission_error_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            docs = Path(tmp)
            self.write_valid_docs(docs)
            original_lstat = Path.lstat

            def denied_lstat(path: Path):
                if path == docs:
                    raise PermissionError(EACCES, "Permission denied", str(path))
                return original_lstat(path)

            with mock.patch.object(Path, "lstat", new=denied_lstat):
                errors = self.validator.validate(docs)
        self.assertEqual(errors, ["docs directory: cannot access directory: Permission denied"])

    def test_document_lstat_permission_error_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            docs = Path(tmp)
            self.write_valid_docs(docs)
            target = docs / "troubleshooting.md"
            original_lstat = Path.lstat

            def denied_lstat(path: Path):
                if path == target:
                    raise PermissionError(EACCES, "Permission denied", str(path))
                return original_lstat(path)

            with mock.patch.object(Path, "lstat", new=denied_lstat):
                errors = self.validator.validate(docs)
        self.assertEqual(errors, ["troubleshooting.md: cannot access file: Permission denied"])

    def test_check_file_reports_permission_error_from_symlink_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            docs = Path(tmp)
            self.write_valid_docs(docs)
            path = docs / "troubleshooting.md"
            with mock.patch.object(
                Path,
                "is_symlink",
                side_effect=PermissionError(EACCES, "Permission denied", str(path)),
            ):
                errors = self.validator.check_file(path, (), ())
        self.assertEqual(errors, ["troubleshooting.md: cannot read file: Permission denied"])


if __name__ == "__main__":
    unittest.main()
