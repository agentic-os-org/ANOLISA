#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for kernel-dev reference command validation."""

from __future__ import annotations

import importlib.util
import tempfile
import unittest
from pathlib import Path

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

    def test_main_returns_zero_for_repository_docs(self) -> None:
        self.assertEqual(self.validator.main(), 0)


if __name__ == "__main__":
    unittest.main()
