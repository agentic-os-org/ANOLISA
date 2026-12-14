"""Local regression checks for the package replay harness."""

import tempfile
import tomllib
import unittest
from pathlib import Path

import corpus


class CorpusTests(unittest.TestCase):
    def test_coverage_requires_distinct_public_components(self):
        with (corpus.HERE / "corpus.lock.toml").open("rb") as lock:
            sources = tomllib.load(lock)["archive"]
        corpus.check_coverage(sources)
        with self.assertRaisesRegex(ValueError, "duplicate"):
            corpus.check_coverage(sources + sources)
        with self.assertRaisesRegex(ValueError, "20 functional"):
            corpus.check_coverage([])
        for source in sources:
            for package in source["package"]:
                package.pop("skills", None)
        with self.assertRaisesRegex(ValueError, "20 functional"):
            corpus.check_coverage(sources)

    def test_changed_archive_fails_before_extraction(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            source = {"repo": "owner/repo", "rev": "123", "sha256": "0" * 64}
            (cache / "owner--repo-123.tar.gz").write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
                corpus.unpack(source, cache, True, cache / "source")
            self.assertFalse((cache / "source").exists())

    def test_fixture_detects_changed_expectations(self):
        root = corpus.HERE / "reports"
        package = {
            "tree": corpus.git_tree(root).hex(),
            "skills": ["summarize"],
            "servers": ["docs:stdio", "offline:stdio"],
            "diagnostics": ["skip-server mcp.json#/mcpServers/invalid/unexpected"],
        }
        self.assertEqual(corpus.check_package(root, package, False), (1, 2, 1))
        for key in ("skills", "servers", "diagnostics", "tree"):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, key):
                corpus.check_package(root, {**package, key: []}, False)


if __name__ == "__main__":
    unittest.main()
