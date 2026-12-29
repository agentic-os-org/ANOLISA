#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for cosh-guide symlink and junction validation helpers."""

from __future__ import annotations

import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "others"
    / "cosh-guide"
    / "scripts"
    / "validate-docs.py"
)


def load_validator():
    spec = importlib.util.spec_from_file_location("cosh_guide_validate_links", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class CoshGuideLinkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.validator = load_validator()

    def test_is_link_or_junction_detects_symlink_and_junction(self) -> None:
        path = Path("reference")
        with patch.object(Path, "is_symlink", return_value=True):
            self.assertTrue(self.validator._is_link_or_junction(path))
        with (
            patch.object(Path, "is_symlink", return_value=False),
            patch.object(Path, "is_junction", create=True, return_value=True),
        ):
            self.assertTrue(self.validator._is_link_or_junction(path))
        with (
            patch.object(Path, "is_symlink", return_value=False),
            patch.object(Path, "is_junction", create=True, return_value=False),
        ):
            self.assertFalse(self.validator._is_link_or_junction(path))

    def test_inspect_reference_dir_rejects_junction_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            refs = Path(tmp)
            (refs / "features.md").write_text(
                "~/.copilot-shell/locales/es.js", encoding="utf-8"
            )
            with patch.object(
                self.validator,
                "_is_link_or_junction",
                side_effect=lambda path: path == refs,
            ):
                files, errors = self.validator._inspect_reference_dir(refs)
        self.assertEqual(files, [])
        self.assertIn("reference directory: symlink or junction", "\n".join(errors))

    def test_check_file_rejects_junction_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "features.md"
            target.write_text("~/.copilot-shell/locales/es.js", encoding="utf-8")
            with patch.object(
                self.validator,
                "_is_link_or_junction",
                side_effect=lambda path: path == target,
            ):
                errors = self.validator.check_file(target, (), ())
        self.assertIn("features.md: symlink or junction", "\n".join(errors))

    def test_validate_rejects_junction_reference_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            refs = Path(tmp)
            (refs / "features.md").write_text(
                "~/.copilot-shell/locales/es.js", encoding="utf-8"
            )
            with patch.object(
                self.validator,
                "_is_link_or_junction",
                side_effect=lambda path: path == refs,
            ):
                errors = self.validator.validate(refs)
        self.assertIn("reference directory: symlink or junction", "\n".join(errors))


if __name__ == "__main__":
    unittest.main()
