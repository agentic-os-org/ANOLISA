"""Regression tests for COSH manifest sync hardening."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
PACKAGING = ROOT / "packaging"
RELEASE_CATALOG = PACKAGING / "release_catalog.py"
COSH_MANIFESTS = PACKAGING / "cosh_manifests.py"


def _load_module(name: str, path: Path):
    with mock.patch.object(sys, "path", [str(PACKAGING), *sys.path]):
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module


def _run_cli(script: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(script), *args], capture_output=True, text=True
    )


def _make_cosh_source(root: Path) -> Path:
    (root / "packaging").mkdir(parents=True)
    (root / "packaging" / "released-skills.txt").write_text(
        "devops/released\n", encoding="utf-8"
    )
    skill = root / "devops" / "released"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: released\n---\n", encoding="utf-8")
    payload = json.dumps({"name": "fixture", "version": "1.0.0", "skills": "."})
    for manifest in (
        root / "cosh-extension.json",
        root / "devops" / "cosh-extension.json",
    ):
        manifest.write_text(payload, encoding="utf-8")
    return root


class CoshManifestHardeningTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.cosh = _load_module("cosh_manifests_hardening", COSH_MANIFESTS)

    def _tmp(self) -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return Path(tmp.name)

    def _assert_no_tmp(self, directory: Path) -> None:
        self.assertEqual(
            [p.name for p in directory.iterdir() if p.name.endswith(".tmp")], []
        )

    @unittest.skipUnless(os.name == "posix", "POSIX symlinks are required")
    def test_rejects_symlinked_category_directory_without_overwriting_target(
        self,
    ) -> None:
        tmp = self._tmp()
        source = _make_cosh_source(tmp / "src")
        outside = tmp / "outside_cat"
        outside.mkdir()
        outside_manifest = outside / "cosh-extension.json"
        original = json.dumps({"name": "outside", "skills": ["keep"]}) + "\n"
        outside_manifest.write_text(original, encoding="utf-8")
        (source / "linked").symlink_to(outside)

        for write_flag in (False, True):
            with self.subTest(write=write_flag), self.assertRaises(ValueError):
                self.cosh.sync_manifests(source, write=write_flag)
        self.assertEqual(outside_manifest.read_text(encoding="utf-8"), original)

    @unittest.skipUnless(os.name == "posix", "POSIX symlinks are required")
    def test_rejects_symlinked_manifest_files_including_dangling(self) -> None:
        for case in ("root", "category", "dangling"):
            with self.subTest(case=case):
                tmp = self._tmp()
                source = _make_cosh_source(tmp / "src")
                outside = tmp / "outside.json"
                original = json.dumps({"name": "secret", "skills": ["keep"]}) + "\n"
                outside.write_text(original, encoding="utf-8")
                rel = (
                    "cosh-extension.json"
                    if case == "root"
                    else "devops/cosh-extension.json"
                )
                target = source / rel
                target.unlink()
                target.symlink_to(
                    tmp / "nonexistent.json" if case == "dangling" else outside
                )
                with self.assertRaises(ValueError):
                    self.cosh.sync_manifests(source, write=True)
                self.assertEqual(outside.read_text(encoding="utf-8"), original)

    def test_rejects_non_object_json_manifest_cleanly_in_api_and_cli(self) -> None:
        for bad_json in ("[]", '"text"', "42", "null"):
            with self.subTest(bad_json=bad_json):
                source = _make_cosh_source(self._tmp() / "src")
                root_manifest = source / "cosh-extension.json"
                original_root = root_manifest.read_text(encoding="utf-8")
                (source / "devops" / "cosh-extension.json").write_text(
                    bad_json, encoding="utf-8"
                )
                with self.assertRaises(ValueError):
                    self.cosh.sync_manifests(source, write=True)
                self.assertEqual(
                    root_manifest.read_text(encoding="utf-8"), original_root
                )

        source = _make_cosh_source(self._tmp() / "src")
        shutil.copyfile(RELEASE_CATALOG, source / "packaging" / "release_catalog.py")
        script = source / "packaging" / "cosh_manifests.py"
        shutil.copyfile(COSH_MANIFESTS, script)
        (source / "cosh-extension.json").write_text("[]\n", encoding="utf-8")
        result = _run_cli(script)
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("Traceback", result.stderr)
        self.assertIn("JSON object", result.stderr)

    def test_atomic_write_preserves_original_and_cleans_temp_file_on_error(
        self,
    ) -> None:
        source = _make_cosh_source(self._tmp() / "src")
        root_manifest = source / "cosh-extension.json"
        original = root_manifest.read_text(encoding="utf-8")
        with (
            mock.patch.object(
                self.cosh.os, "replace", side_effect=OSError("replace failed")
            ),
            self.assertRaises(OSError),
        ):
            self.cosh.sync_manifests(source, write=True)
        self.assertEqual(root_manifest.read_text(encoding="utf-8"), original)
        self._assert_no_tmp(source)
        self._assert_no_tmp(source / "devops")

        if os.name == "posix":
            root_manifest.chmod(0o640)
        self.cosh.sync_manifests(source, write=True)
        skills = json.loads(root_manifest.read_text(encoding="utf-8"))["skills"]
        self.assertEqual(skills, ["devops/released"])
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(root_manifest.stat().st_mode), 0o640)
        self._assert_no_tmp(source)

        new_manifest = source / "new-cosh-extension.json"
        self.cosh._write_text_atomic(new_manifest, '{"skills": []}\n')
        self.assertEqual(
            new_manifest.read_text(encoding="utf-8"), '{"skills": []}\n'
        )
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(new_manifest.stat().st_mode), 0o644)
        self._assert_no_tmp(source)


if __name__ == "__main__":
    unittest.main()
