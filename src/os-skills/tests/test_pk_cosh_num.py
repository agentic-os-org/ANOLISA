"""Offline regression tests for numeric metadata in COSH manifests."""

import json
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path


PACKAGING = Path(__file__).resolve().parents[1] / "packaging"
sys.path.insert(0, str(PACKAGING))
from cosh_manifests import sync_manifests


class CoshNumericMetadataTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.source = Path(temporary.name)
        packaging = self.source / "packaging"
        packaging.mkdir()
        (packaging / "released-skills.txt").write_text(
            "devops/released\n", encoding="utf-8"
        )
        skill = self.source / "devops/released"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("fixture\n", encoding="utf-8")
        self.root = self.source / "cosh-extension.json"
        self.category = self.source / "devops/cosh-extension.json"
        self.category.write_text('{"skills": []}\n', encoding="utf-8")

    @staticmethod
    def strict_load(text: str) -> dict:
        def reject_constant(value: str) -> None:
            raise AssertionError("non-standard JSON constant: " + value)

        return json.loads(
            text, parse_float=Decimal, parse_constant=reject_constant
        )

    def write_root(self, text: str) -> None:
        self.root.write_text(text, encoding="utf-8")

    def test_preserves_precise_and_extreme_numeric_literals(self) -> None:
        original = (
            '{"skills": [], "ratio": 0.1234567890123456789, '
            '"huge": 1e400, "tiny": -2.50e-400, '
            '"nested": {"ratio": 9.876543210987654321}}'
        )
        self.write_root(original)

        changed = sync_manifests(self.source, write=True)

        self.assertEqual(changed, [self.root, self.category])
        updated = self.root.read_text(encoding="utf-8")
        self.assertIn("0.1234567890123456789", updated)
        self.assertIn("1e400", updated)
        self.assertIn("-2.50e-400", updated)
        self.assertIn("9.876543210987654321", updated)
        manifest = self.strict_load(updated)
        self.assertEqual(manifest["skills"], ["devops/released"])
        self.assertEqual(
            manifest["ratio"], Decimal("0.1234567890123456789")
        )
        self.assertEqual(manifest["huge"], Decimal("1e400"))
        self.assertEqual(manifest["tiny"], Decimal("-2.50e-400"))
        self.assertEqual(
            manifest["nested"]["ratio"], Decimal("9.876543210987654321")
        )

    def test_missing_skills_key_is_inserted_without_reencoding_metadata(self) -> None:
        original = '{"name":"fixture","limit":1.234567890123456789e-99}\n'
        self.write_root(original)

        changed = sync_manifests(self.source, write=True)

        self.assertIn(self.root, changed)
        updated = self.root.read_text(encoding="utf-8")
        self.assertIn("1.234567890123456789e-99", updated)
        manifest = self.strict_load(updated)
        self.assertEqual(manifest["skills"], ["devops/released"])
        self.assertEqual(manifest["limit"], Decimal("1.234567890123456789e-99"))

    def test_nested_skills_key_is_metadata_and_top_level_value_changes(self) -> None:
        original = (
            '{"metadata":{"skills":["keep"],"ratio":1e400},'
            '"skills":[],"ratio":0.0000000000000000001}'
        )
        self.write_root(original)

        sync_manifests(self.source, write=True)

        updated = self.strict_load(self.root.read_text(encoding="utf-8"))
        self.assertEqual(updated["skills"], ["devops/released"])
        self.assertEqual(updated["metadata"]["skills"], ["keep"])
        self.assertEqual(updated["metadata"]["ratio"], Decimal("1e400"))
        self.assertEqual(updated["ratio"], Decimal("0.0000000000000000001"))

    def test_write_is_idempotent_after_numeric_safe_update(self) -> None:
        self.write_root('{"skills":[],"ratio":3.1415926535897932384626}')

        sync_manifests(self.source, write=True)
        first = self.root.read_bytes()
        self.assertEqual(sync_manifests(self.source, write=True), [])

        self.assertEqual(self.root.read_bytes(), first)
        self.assertEqual(sync_manifests(self.source, write=False), [])

    def test_check_mode_reports_change_without_writing_numeric_metadata(self) -> None:
        original = '{"skills":[],"ratio":1e400,"nested":{"small":1e-400}}'
        self.write_root(original)

        changed = sync_manifests(self.source, write=False)

        self.assertEqual(changed, [self.root, self.category])
        self.assertEqual(self.root.read_text(encoding="utf-8"), original)
        self.assertEqual(self.category.read_text(encoding="utf-8"), '{"skills": []}\n')

    def test_nonstandard_json_constants_are_rejected(self) -> None:
        for literal in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(literal=literal):
                original = '{"skills":[],"ratio":' + literal + "}"
                self.write_root(original)

                with self.assertRaises(ValueError):
                    sync_manifests(self.source, write=True)

                self.assertEqual(self.root.read_text(encoding="utf-8"), original)


if __name__ == "__main__":
    unittest.main()
