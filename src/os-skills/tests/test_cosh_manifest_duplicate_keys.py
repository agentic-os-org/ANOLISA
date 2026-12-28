"""Offline regression tests for duplicate COSH manifest object members."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Tuple
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
PACKAGING = ROOT / "packaging"
with patch.object(sys, "path", [str(PACKAGING), *sys.path]):
    from cosh_manifests import sync_manifests


@contextmanager
def fixture(
    root_text: str,
    category_text: str = '{"skills":["kernel-dev"]}',
) -> Iterator[Tuple[Path, Path]]:
    """Create a minimal release catalog and its root and category manifests."""
    with tempfile.TemporaryDirectory() as directory:
        source = Path(directory)
        (source / "packaging").mkdir()
        (source / "packaging/released-skills.txt").write_text(
            "devops/kernel-dev\n", encoding="utf-8"
        )
        skill = source / "devops/kernel-dev"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("fixture\n", encoding="utf-8")
        root_manifest = source / "cosh-extension.json"
        root_manifest.write_text(root_text, encoding="utf-8")
        category_manifest = source / "devops/cosh-extension.json"
        category_manifest.write_text(category_text, encoding="utf-8")
        yield source, root_manifest


class CoshManifestDuplicateKeyTest(unittest.TestCase):
    """Ensure duplicate JSON members fail with a JSON path before any rewrite."""

    def assert_duplicate_rejected(
        self, text: str, key: str, json_path: str, write: bool = False
    ) -> None:
        with fixture(text) as (source, manifest):
            original = manifest.read_bytes()
            with self.assertRaises(ValueError) as raised:
                sync_manifests(source, write=write)
            message = str(raised.exception)
            self.assertIn(str(manifest), message)
            self.assertIn(
                f"duplicate COSH manifest key {key!r} at {json_path}", message
            )
            self.assertEqual(manifest.read_bytes(), original)

    def test_root_duplicate_key_is_rejected(self) -> None:
        self.assert_duplicate_rejected(
            '{"skills":["old"],"skills":["devops/kernel-dev"]}',
            "skills",
            "$.skills",
        )

    def test_root_duplicate_key_is_rejected_in_write_mode(self) -> None:
        self.assert_duplicate_rejected(
            '{"name":"fixture","skills":[],"skills":[]}',
            "skills",
            "$.skills",
            write=True,
        )

    def test_escaped_key_collides_with_plain_key(self) -> None:
        self.assert_duplicate_rejected(
            '{"\\u0073kills":["old"],"skills":["devops/kernel-dev"]}',
            "skills",
            "$.skills",
        )

    def test_nested_duplicate_key_reports_json_path(self) -> None:
        self.assert_duplicate_rejected(
            '{"metadata":{"source":"one","source":"two"},'
            '"skills":["devops/kernel-dev"]}',
            "source",
            "$.metadata.source",
        )

    def test_array_element_duplicate_key_reports_json_path(self) -> None:
        self.assert_duplicate_rejected(
            '{"items":[{"id":"one","id":"two"}],'
            '"skills":["devops/kernel-dev"]}',
            "id",
            "$.items[0].id",
        )

    def test_category_manifest_duplicate_reports_category_path(self) -> None:
        category = '{"skills":["kernel-dev"],"skills":["kernel-dev"]}'
        with fixture('{"skills":["devops/kernel-dev"]}', category) as (
            source,
            _root,
        ):
            category_path = source / "devops/cosh-extension.json"
            with self.assertRaises(ValueError) as raised:
                sync_manifests(source, write=False)
            self.assertIn(str(category_path), str(raised.exception))
            self.assertIn(
                "duplicate COSH manifest key 'skills' at $.skills",
                str(raised.exception),
            )

    def test_duplicate_prevents_partial_rewrite(self) -> None:
        root = '{"skills":[]}'
        category = '{"skills":["kernel-dev"],"skills":["wrong"]}'
        with fixture(root, category) as (source, root_path):
            original_root = root_path.read_bytes()
            with self.assertRaises(ValueError):
                sync_manifests(source, write=True)
            self.assertEqual(root_path.read_bytes(), original_root)

    def test_same_key_in_separate_objects_is_allowed(self) -> None:
        root = (
            '{"metadata":{"skills":["metadata"]},'
            '"skills":["devops/kernel-dev"]}'
        )
        with fixture(root) as (source, _manifest):
            self.assertEqual(sync_manifests(source, write=False), [])

    def test_valid_manifests_still_sync(self) -> None:
        root = '{"name":"fixture","skills":[],"version":"1"}'
        category = '{"name":"category","skills":["kernel-dev"]}'
        with fixture(root, category) as (source, manifest):
            self.assertEqual(sync_manifests(source, write=False), [manifest])
            self.assertEqual(sync_manifests(source, write=True), [manifest])
            parsed = json.loads(manifest.read_text(encoding="utf-8"))
            self.assertEqual(parsed["skills"], ["devops/kernel-dev"])
            self.assertEqual(parsed["name"], "fixture")
            self.assertEqual(parsed["version"], "1")
            self.assertEqual(sync_manifests(source, write=False), [])


if __name__ == "__main__":
    unittest.main()
