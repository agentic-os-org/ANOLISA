"""Local regression checks for the package replay harness."""

import io
import tempfile
import tomllib
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import corpus


class CorpusTests(unittest.TestCase):
    def test_tree_preserves_link_target_spelling(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            link = root / "link"
            link.symlink_to("./target")
            dotted = corpus.git_tree(root)
            link.unlink()
            link.symlink_to("target")
            self.assertNotEqual(dotted, corpus.git_tree(root))

    def test_package_difference_does_not_stop_replay(self):
        source = {
            "repo": "owner/repo",
            "rev": "123",
            "package": [{"path": "first"}, {"path": "second"}],
        }
        log = io.StringIO()
        with (
            patch.object(corpus, "unpack"),
            patch.object(
                corpus, "check_package", side_effect=[ValueError("mismatch"), (1, 0, 0)]
            ),
            redirect_stdout(log),
        ):
            status = corpus.replay([source], Path("."), fetch=True, mount=True)
        self.assertEqual(status, 1)
        self.assertIn("FAIL owner/repo@123/first", log.getvalue())
        self.assertIn("PASS owner/repo@123/second", log.getvalue())
        self.assertIn("1 failed, 1 passed", log.getvalue())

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

    def test_failed_archive_skips_only_its_packages(self):
        sources = [
            {
                "repo": "owner/a",
                "rev": "123",
                "package": [{"path": "a"}, {"path": "b"}],
            },
            {"repo": "owner/b", "rev": "456", "package": [{"path": "c"}]},
        ]
        log = io.StringIO()
        with (
            patch.object(
                corpus, "unpack", side_effect=[ValueError("bad digest"), None]
            ),
            patch.object(corpus, "check_package", return_value=(1, 0, 0)) as check,
            redirect_stdout(log),
        ):
            status = corpus.replay(sources, Path("."), fetch=False, mount=False)
        check.assert_called_once()
        self.assertEqual(check.call_args.args[1], {"path": "c"})
        self.assertEqual(status, 1)
        self.assertIn("2 failed, 1 passed", log.getvalue())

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
