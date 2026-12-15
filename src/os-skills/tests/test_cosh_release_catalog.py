"""Verify the checked-in COSH source extension manifests."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
PACKAGING = ROOT / "packaging"
with patch.object(sys, "path", [str(PACKAGING), *sys.path]):
    from cosh_manifests import sync_manifests


class CoshReleaseCatalogTest(unittest.TestCase):
    def test_source_extension_manifests_match_release_catalog(self) -> None:
        result = subprocess.run(
            [sys.executable, str(PACKAGING / "cosh_manifests.py")],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_catalog_excludes_unreleased_skill_from_both_extension_entries(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            packaging = source / "packaging"
            packaging.mkdir()
            (packaging / "released-skills.txt").write_text("devops/released\n", encoding="utf-8")
            for name in ("released", "unreleased"):
                skill = source / "devops" / name / "SKILL.md"
                skill.parent.mkdir(parents=True)
                skill.write_text(f"---\nname: {name}\n---\n", encoding="utf-8")

            root_manifest = source / "cosh-extension.json"
            category_manifest = source / "devops/cosh-extension.json"
            for path in (root_manifest, category_manifest):
                path.write_text(
                    json.dumps({"name": "fixture", "version": "1.0.0", "skills": "."}),
                    encoding="utf-8",
                )

            self.assertEqual(sync_manifests(source, write=False), [root_manifest, category_manifest])
            self.assertEqual(json.loads(root_manifest.read_text(encoding="utf-8"))["skills"], ".")
            self.assertEqual(sync_manifests(source, write=True), [root_manifest, category_manifest])
            self.assertEqual(sync_manifests(source, write=False), [])
            self.assertEqual(
                json.loads(root_manifest.read_text(encoding="utf-8")),
                {"name": "fixture", "version": "1.0.0", "skills": ["devops/released"]},
            )
            self.assertEqual(
                json.loads(category_manifest.read_text(encoding="utf-8")),
                {"name": "fixture", "version": "1.0.0", "skills": ["released"]},
            )

    def _create_fixture(self, source: Path) -> tuple[Path, Path]:
        packaging = source / "packaging"
        packaging.mkdir()
        (packaging / "released-skills.txt").write_text("devops/released\n", encoding="utf-8")
        skill = source / "devops" / "released" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("---\nname: released\n---\n", encoding="utf-8")
        root_manifest = source / "cosh-extension.json"
        category_manifest = source / "devops" / "cosh-extension.json"
        for path in (root_manifest, category_manifest):
            path.write_text(
                json.dumps({"name": "fixture", "version": "1.0.0", "skills": "."}),
                encoding="utf-8",
            )
        return root_manifest, category_manifest

    def test_rejects_non_object_manifest_before_modifying_any_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            root_manifest, category_manifest = self._create_fixture(source)
            original_root = root_manifest.read_text(encoding="utf-8")
            category_manifest.write_text("[]\n", encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "JSON object"):
                sync_manifests(source, write=True)

            self.assertEqual(root_manifest.read_text(encoding="utf-8"), original_root)
            self.assertEqual(category_manifest.read_text(encoding="utf-8"), "[]\n")

    def test_rejects_symlinked_manifest_and_dangling_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            root_manifest, category_manifest = self._create_fixture(source)
            original_root = root_manifest.read_text(encoding="utf-8")

            # Valid symlinked manifest in an extra category
            outside = source / "outside.json"
            outside.write_text(json.dumps({"name": "ext", "skills": []}), encoding="utf-8")
            extra_dir = source / "extra"
            extra_dir.mkdir()
            linked_manifest = extra_dir / "cosh-extension.json"
            try:
                linked_manifest.symlink_to(outside)
            except OSError:
                self.skipTest("symlinks are not supported in this environment")

            with self.assertRaisesRegex(ValueError, "symlink"):
                sync_manifests(source, write=True)
            self.assertEqual(root_manifest.read_text(encoding="utf-8"), original_root)

            # Dangling symlink manifest
            linked_manifest.unlink()
            linked_manifest.symlink_to(source / "does-not-exist.json")
            with self.assertRaisesRegex(ValueError, "symlink"):
                sync_manifests(source, write=True)
            self.assertEqual(root_manifest.read_text(encoding="utf-8"), original_root)
            self.assertEqual(
                json.loads(category_manifest.read_text(encoding="utf-8"))["skills"],
                ".",
            )

    def test_rejects_symlinked_category_directory(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            source = base / "source"
            source.mkdir()
            root_manifest, _ = self._create_fixture(source)
            original_root = root_manifest.read_text(encoding="utf-8")

            real_dir = base / "outside_cat"
            real_dir.mkdir()
            (real_dir / "cosh-extension.json").write_text(
                json.dumps({"name": "ext", "skills": ["stale"]}),
                encoding="utf-8",
            )
            linked_dir = source / "linked-cat"
            try:
                linked_dir.symlink_to(real_dir, target_is_directory=True)
            except OSError:
                self.skipTest("symlinks are not supported in this environment")

            with self.assertRaisesRegex(ValueError, "symlink"):
                sync_manifests(source, write=True)
            self.assertEqual(root_manifest.read_text(encoding="utf-8"), original_root)

    def test_atomic_write_preserves_mode_bits_and_leaves_no_temp_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            root_manifest, category_manifest = self._create_fixture(source)
            if os.name != "nt":
                root_manifest.chmod(0o640)
                category_manifest.chmod(0o600)

            sync_manifests(source, write=True)

            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(root_manifest.stat().st_mode), 0o640)
                self.assertEqual(stat.S_IMODE(category_manifest.stat().st_mode), 0o600)
            self.assertEqual(list(source.glob("*.tmp")), [])
            self.assertEqual(list((source / "devops").glob("*.tmp")), [])


if __name__ == "__main__":
    unittest.main()
