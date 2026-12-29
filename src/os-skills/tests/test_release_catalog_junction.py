#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for junction rejection in the release catalog."""

from __future__ import annotations

import importlib.util
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "packaging/release_catalog.py"


def load_catalog_module():
    spec = importlib.util.spec_from_file_location("release_catalog_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ReleaseCatalogJunctionTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.source = Path(temporary.name)
        (self.source / "packaging").mkdir()
        (self.source / "packaging/released-skills.txt").write_text(
            "devops/released\n", encoding="utf-8"
        )
        skill = self.source / "devops" / "released"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("released\n", encoding="utf-8")
        self.skill = skill

    def test_junction_skill_directory_is_rejected(self) -> None:
        catalog = load_catalog_module()
        skill = self.skill

        def fake_is_junction(path: Path) -> bool:
            return path == skill

        with patch.object(Path, "is_junction", fake_is_junction, create=True):
            with self.assertRaises(ValueError) as raised:
                catalog.read_catalog(self.source)
        self.assertIn("devops/released", str(raised.exception).replace("\\", "/"))

    def test_junction_payload_entry_is_rejected(self) -> None:
        catalog = load_catalog_module()
        extra = self.skill / "extra"
        extra.mkdir()
        (extra / "file.txt").write_text("payload\n", encoding="utf-8")

        def fake_is_junction(path: Path) -> bool:
            return path == extra

        with patch.object(Path, "is_junction", fake_is_junction, create=True):
            with self.assertRaises(ValueError) as raised:
                catalog.check_payload(self.source, [Path("devops/released")])
        self.assertIn(
            "devops/released/extra", str(raised.exception).replace("\\", "/")
        )

    def test_junction_without_is_junction_uses_reparse_tag(self) -> None:
        catalog = load_catalog_module()
        skill = self.skill
        original_lstat = Path.lstat

        def fake_lstat(path: Path):
            result = original_lstat(path)
            if path == skill:
                return types.SimpleNamespace(
                    st_mode=result.st_mode, st_reparse_tag=0xA0000003
                )
            return result

        with (
            patch.object(Path, "is_junction", None, create=True),
            patch.object(Path, "lstat", fake_lstat),
        ):
            with self.assertRaises(ValueError) as raised:
                catalog.read_catalog(self.source)
        self.assertIn("devops/released", str(raised.exception).replace("\\", "/"))

    def test_regular_skill_without_junctions_still_passes(self) -> None:
        catalog = load_catalog_module()
        with patch.object(Path, "is_junction", lambda path: False, create=True):
            self.assertEqual(
                catalog.read_catalog(self.source), [Path("devops/released")]
            )
            catalog.check_payload(self.source, [Path("devops/released")])


if __name__ == "__main__":
    unittest.main()
