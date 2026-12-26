#!/usr/bin/env python3
"""Exercise CI image catalog validation and change selection in a real Git repo."""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import ci_image_catalog as catalog

IMAGES = [
    {"alias": "img-a", "context": "ctx-a"},
    {"alias": "img-b", "context": "ctx-b"},
]


class CatalogRepoTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cwd = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, self.cwd)
        self.git("init", "-q")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "user.name", "Catalog Test")
        for image in IMAGES:
            self.write_dockerfile(image["context"])
        self.write_catalog(IMAGES)

    def git(self, *args: str) -> str:
        return subprocess.check_output(["git", *args], text=True).strip()

    def write_dockerfile(self, context: str, body: str = "FROM scratch\n") -> Path:
        directory = self.root / ".github/runner-images" / context
        directory.mkdir(parents=True, exist_ok=True)
        dockerfile = directory / "Dockerfile"
        dockerfile.write_text(body)
        return dockerfile

    def write_catalog(self, value: object) -> None:
        path = self.root / ".github/runner-images/catalog.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value if isinstance(value, str) else json.dumps(value))

    def commit(self, message: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")

    def selected_after(self, mutate) -> list:
        base = self.commit("base")
        mutate()
        self.commit("change")
        return catalog.selected(catalog.load_images(), base)


class LoadImagesTest(CatalogRepoTest):
    def test_valid_catalog(self) -> None:
        self.assertEqual(catalog.load_images(), IMAGES)

    def test_rejects_non_list_catalog(self) -> None:
        self.write_catalog({"alias": "img-a", "context": "ctx-a"})
        with self.assertRaises(ValueError):
            catalog.load_images()

    def test_rejects_extra_or_missing_keys(self) -> None:
        for entry in (
            {"alias": "img-a", "context": "ctx-a", "extra": True},
            {"alias": "img-a"},
        ):
            self.write_catalog([entry])
            with self.assertRaises(ValueError):
                catalog.load_images()

    def test_rejects_bad_slugs_and_short_alias(self) -> None:
        for entry in (
            {"alias": "Img_A", "context": "ctx-a"},
            {"alias": "img-a", "context": "../ctx-a"},
            {"alias": "a", "context": "ctx-a"},
            {"alias": "img--a", "context": "ctx-a"},
        ):
            self.write_catalog([entry])
            with self.assertRaises(ValueError):
                catalog.load_images()

    def test_rejects_duplicate_alias(self) -> None:
        self.write_catalog([IMAGES[0], {"alias": "img-a", "context": "ctx-b"}])
        with self.assertRaises(ValueError):
            catalog.load_images()

    def test_rejects_missing_dockerfile(self) -> None:
        (self.root / ".github/runner-images/ctx-a/Dockerfile").unlink()
        with self.assertRaises(ValueError):
            catalog.load_images()

    def test_rejects_symlinked_dockerfile(self) -> None:
        dockerfile = self.root / ".github/runner-images/ctx-a/Dockerfile"
        dockerfile.unlink()
        dockerfile.symlink_to(self.root / ".github/runner-images/ctx-b/Dockerfile")
        with self.assertRaises(ValueError):
            catalog.load_images()


class SelectedTest(CatalogRepoTest):
    def test_unusable_base_selects_everything(self) -> None:
        self.commit("base")
        images = catalog.load_images()
        for base in ("", "main", "0" * 40, "Z" * 40):
            self.assertEqual(catalog.selected(images, base), images)

    def test_unrelated_change_selects_nothing(self) -> None:
        selected = self.selected_after(
            lambda: (self.root / "README.md").write_text("docs\n")
        )
        self.assertEqual(selected, [])

    def test_context_change_selects_only_that_image(self) -> None:
        selected = self.selected_after(
            lambda: self.write_dockerfile("ctx-b", "FROM scratch\n# changed\n")
        )
        self.assertEqual(selected, [IMAGES[1]])

    def test_similar_context_prefix_does_not_select(self) -> None:
        def mutate() -> None:
            self.write_dockerfile("ctx-a2")

        self.assertEqual(self.selected_after(mutate), [])

    def test_new_entry_selects_only_the_new_image(self) -> None:
        def mutate() -> None:
            self.write_dockerfile("ctx-c")
            self.write_catalog([*IMAGES, {"alias": "img-c", "context": "ctx-c"}])

        self.assertEqual(
            self.selected_after(mutate), [{"alias": "img-c", "context": "ctx-c"}]
        )

    def test_alias_change_rebuilds_the_image(self) -> None:
        def mutate() -> None:
            self.write_catalog([{"alias": "img-a2", "context": "ctx-a"}, IMAGES[1]])

        self.assertEqual(
            self.selected_after(mutate), [{"alias": "img-a2", "context": "ctx-a"}]
        )

    def test_workflow_or_script_change_selects_everything(self) -> None:
        for path in (
            ".github/workflows/sec-core-ci-image.yaml",
            ".github/scripts/ci_image_catalog.py",
        ):
            with self.subTest(path=path):
                target = self.root / path
                target.parent.mkdir(parents=True, exist_ok=True)
                selected = self.selected_after(
                    lambda target=target: target.write_text("# changed\n")
                )
                self.assertEqual(selected, IMAGES)
                target.unlink()
                self.commit("reset")

    def test_corrupt_previous_catalog_selects_everything(self) -> None:
        self.write_catalog("{not json")
        base = self.commit("corrupt base")
        self.write_catalog(IMAGES)
        self.commit("repair catalog")
        self.assertEqual(catalog.selected(catalog.load_images(), base), IMAGES)

    def test_non_list_previous_catalog_selects_everything(self) -> None:
        self.write_catalog({"alias": "img-a", "context": "ctx-a"})
        base = self.commit("object base")
        self.write_catalog(IMAGES)
        self.commit("list catalog")
        self.assertEqual(catalog.selected(catalog.load_images(), base), IMAGES)

    def test_missing_previous_catalog_selects_everything(self) -> None:
        (self.root / ".github/runner-images/catalog.json").unlink()
        base = self.commit("no catalog")
        self.write_catalog(IMAGES)
        self.commit("add catalog")
        self.assertEqual(catalog.selected(catalog.load_images(), base), IMAGES)


if __name__ == "__main__":
    unittest.main()
