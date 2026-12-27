#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for cosh-guide reference validation."""

from __future__ import annotations

import importlib.util
import tempfile
import unittest
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "others"
    / "cosh-guide"
    / "scripts"
    / "validate-docs.py"
)


def load_validator():
    spec = importlib.util.spec_from_file_location("cosh_guide_validate_docs", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class TestCoshGuideDocs(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not SCRIPT.is_file():
            raise unittest.SkipTest(f"missing script: {SCRIPT}")
        cls.validator = load_validator()

    def test_repository_references_pass(self) -> None:
        self.assertEqual(self.validator.validate(), [])

    def test_misspelled_coplit_shell_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            refs = Path(tmp)
            (refs / "features.md").write_text(
                "// ~/.coplit-shell/locales/es.js\n", encoding="utf-8"
            )
            errors = self.validator.validate(refs)
        joined = "\n".join(errors)
        self.assertIn("coplit-shell", joined)
        self.assertIn("missing required pattern", joined)

    def test_missing_locale_example_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            refs = Path(tmp)
            (refs / "features.md").write_text(
                "Create files in ~/.copilot-shell/locales/\n", encoding="utf-8"
            )
            errors = self.validator.validate(refs)
        joined = "\n".join(errors)
        self.assertIn("~/.copilot-shell/locales/es.js", joined)

    def test_empty_reference_directory_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            errors = self.validator.validate(Path(tmp))
        self.assertEqual(errors, ["no reference markdown files found"])

    def test_main_returns_zero_for_repository_references(self) -> None:
        self.assertEqual(self.validator.main(), 0)


if __name__ == "__main__":
    unittest.main()
