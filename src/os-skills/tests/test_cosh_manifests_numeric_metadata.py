#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests ensuring cosh_manifests preserves numeric metadata."""

from __future__ import annotations

from decimal import Decimal
import json
import sys
import tempfile
import unittest
from pathlib import Path

PACKAGING_DIR = Path(__file__).resolve().parents[1] / "packaging"
if str(PACKAGING_DIR) not in sys.path:
    sys.path.insert(0, str(PACKAGING_DIR))

import cosh_manifests


def _make_tree(root: Path, root_manifest: str, cat_manifest: str = '{"skills": []}\n') -> Path:
    (root / "packaging").mkdir(parents=True)
    (root / "packaging" / "released-skills.txt").write_text(
        "devops/released\n", encoding="utf-8"
    )
    (root / "devops" / "released").mkdir(parents=True)
    (root / "devops" / "released" / "SKILL.md").write_text("fixture\n", encoding="utf-8")
    (root / "devops" / "cosh-extension.json").write_text(cat_manifest, encoding="utf-8")
    manifest_path = root / "cosh-extension.json"
    manifest_path.write_text(root_manifest, encoding="utf-8")
    return manifest_path


class CoshManifestNumericMetadataTests(unittest.TestCase):
    def test_preserves_precise_decimals_and_extreme_exponents_byte_for_byte(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp)
            original = (
                '{\n'
                '  "skills": [],\n'
                '  "ratio": 0.1234567890123456789,\n'
                '  "huge": 1e400,\n'
                '  "nested": {"neg_zero": -0.0, "fine": 1.00000000000000000001}\n'
                '}\n'
            )
            root_manifest = _make_tree(src, original)

            changed = cosh_manifests.sync_manifests(src, write=True)
            self.assertEqual(len(changed), 2)

            rewritten = root_manifest.read_text(encoding="utf-8")
            self.assertIn('"ratio": 0.1234567890123456789', rewritten)
            self.assertIn('"huge": 1e400', rewritten)
            self.assertIn('"neg_zero": -0.0', rewritten)
            self.assertIn('"fine": 1.00000000000000000001', rewritten)
            self.assertNotIn("Infinity", rewritten)

            parsed = json.loads(rewritten, parse_float=Decimal)
            self.assertEqual(parsed["skills"], ["devops/released"])
            self.assertEqual(parsed["ratio"], Decimal("0.1234567890123456789"))
            self.assertEqual(parsed["huge"], Decimal("1e400"))

            # Follow-up check mode passes with no drift.
            self.assertEqual(cosh_manifests.sync_manifests(src, write=False), [])

    def test_inserts_missing_skills_key_without_reencoding_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp)
            original = (
                '{\n'
                '  "meta": {"skills": ["nested-unchanged"], "weight": 0.1234567890123456789},\n'
                '  "huge": 1e400\n'
                '}\n'
            )
            root_manifest = _make_tree(src, original)

            changed = cosh_manifests.sync_manifests(src, write=True)
            self.assertIn(root_manifest, changed)

            rewritten = root_manifest.read_text(encoding="utf-8")
            self.assertIn('"weight": 0.1234567890123456789', rewritten)
            self.assertIn('"huge": 1e400', rewritten)
            self.assertIn('"skills": ["nested-unchanged"]', rewritten)
            parsed = json.loads(rewritten, parse_float=Decimal)
            self.assertEqual(parsed["skills"], ["devops/released"])
            self.assertEqual(parsed["meta"]["skills"], ["nested-unchanged"])
            self.assertEqual(cosh_manifests.sync_manifests(src, write=False), [])

    def test_inserts_skills_into_empty_object(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp)
            root_manifest = _make_tree(src, "{}\n")

            changed = cosh_manifests.sync_manifests(src, write=True)
            self.assertIn(root_manifest, changed)
            parsed = json.loads(root_manifest.read_text(encoding="utf-8"))
            self.assertEqual(parsed, {"skills": ["devops/released"]})
            self.assertEqual(cosh_manifests.sync_manifests(src, write=False), [])

    def test_nonstandard_json_constants_are_rejected_without_modifying_file(self) -> None:
        for constant in ("NaN", "Infinity", "-Infinity"):
            for write in (False, True):
                with self.subTest(constant=constant, write=write):
                    with tempfile.TemporaryDirectory() as tmp:
                        src = Path(tmp)
                        bad_text = f'{{"skills": [], "bad": {constant}}}\n'
                        root_manifest = _make_tree(src, bad_text)
                        with self.assertRaises(ValueError):
                            cosh_manifests.sync_manifests(src, write=write)
                        self.assertEqual(
                            root_manifest.read_text(encoding="utf-8"), bad_text
                        )

    def test_unchanged_manifest_is_not_rewritten(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp)
            original = '{"skills":["devops/released"],"ratio":0.1234567890123456789,"huge":1e400}\n'
            cat_original = '{"skills":["released"]}\n'
            root_manifest = _make_tree(src, original, cat_manifest=cat_original)

            changed = cosh_manifests.sync_manifests(src, write=True)
            self.assertEqual(changed, [])
            self.assertEqual(root_manifest.read_text(encoding="utf-8"), original)

    def test_non_object_manifest_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp)
            _make_tree(src, '["devops/released"]\n')
            with self.assertRaises(ValueError):
                cosh_manifests.sync_manifests(src, write=False)


if __name__ == "__main__":
    unittest.main()
