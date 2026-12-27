#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for kernel-dev reference command validation."""

from __future__ import annotations

import importlib.util
import io
import tempfile
import unittest
from contextlib import redirect_stderr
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
    spec = importlib.util.spec_from_file_location("kernel_dev_validate_docs", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class TestKernelDevDocsCommands(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not SCRIPT.is_file():
            raise unittest.SkipTest(f"missing script: {SCRIPT}")
        cls.validator = load_validator()

    @classmethod
    def write_valid_docs(cls, docs: Path) -> None:
        for name, required in cls.validator.REQUIRED.items():
            (docs / name).write_text("\n".join(required), encoding="utf-8")

    def test_repository_docs_pass(self) -> None:
        self.assertEqual(self.validator.validate(), [])

    def test_forbidden_patterns_are_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            docs = Path(tmp)
            (docs / "troubleshooting.md").write_text(
                "install * /bin/true\n", encoding="utf-8"
            )
            (docs / "module-signing.md").write_text(
                "sudo scripts/sign-file sha256 key cert module.ko\n",
                encoding="utf-8",
            )
            (docs / "build-performance.md").write_text(
                "ccache --clean\nmake CC=distcc gcc -j8\n",
                encoding="utf-8",
            )
            errors = self.validator.validate(docs)
        joined = "\n".join(errors)
        self.assertIn("install * /bin/true", joined)
        self.assertIn("sudo scripts/sign-file", joined)
        self.assertIn("ccache --clean", joined)
        self.assertIn("make CC=distcc gcc", joined)

    def test_missing_required_patterns_are_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            docs = Path(tmp)
            for name in self.validator.FORBIDDEN:
                (docs / name).write_text("placeholder\n", encoding="utf-8")
            errors = self.validator.validate(docs)
        joined = "\n".join(errors)
        self.assertIn("missing required pattern", joined)
        self.assertIn("mokutil --disable-validation", joined)
        self.assertIn("Change Secure Boot state", joined)
        self.assertIn("CC=\"distcc gcc\"", joined)

    def test_missing_document_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            errors = self.validator.validate(Path(tmp))
        self.assertTrue(any("missing file" in error for error in errors))

    def test_invalid_utf8_document_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            docs = Path(tmp)
            self.write_valid_docs(docs)
            (docs / "troubleshooting.md").write_bytes(b"\xff")
            errors = self.validator.validate(docs)
        self.assertEqual(
            errors, ["troubleshooting.md: cannot read file: invalid UTF-8"]
        )

    def test_unreadable_document_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            docs = Path(tmp)
            self.write_valid_docs(docs)
            original_read_text = Path.read_text

            def read_text_with_denied_document(path: Path, *args, **kwargs) -> str:
                if path.name == "module-signing.md":
                    raise PermissionError(EACCES, "Permission denied", str(path))
                return original_read_text(path, *args, **kwargs)

            with mock.patch.object(
                Path, "read_text", new=read_text_with_denied_document
            ):
                errors = self.validator.validate(docs)
        self.assertEqual(
            errors, ["module-signing.md: cannot read file: Permission denied"]
        )

    def test_main_reports_unreadable_document_and_returns_one(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            docs = Path(tmp)
            self.write_valid_docs(docs)
            (docs / "build-performance.md").write_bytes(b"\xff")
            original_validate = self.validator.validate
            stderr = io.StringIO()
            with mock.patch.object(
                self.validator, "validate", side_effect=lambda: original_validate(docs)
            ), redirect_stderr(stderr):
                returncode = self.validator.main()
        self.assertEqual(returncode, 1)
        self.assertIn(
            "build-performance.md: cannot read file: invalid UTF-8", stderr.getvalue()
        )

    def test_main_returns_zero_for_repository_docs(self) -> None:
        self.assertEqual(self.validator.main(), 0)


if __name__ == "__main__":
    unittest.main()
