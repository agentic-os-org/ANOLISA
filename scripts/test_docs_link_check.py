"""Exercise Git filename discovery and Markdown URL targets through the CLI."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

CHECKER = Path(__file__).with_name("docs-link-check.py")


class DocsLinkCheckTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        (self.root / "docs").mkdir()

    def check_links(self):
        return subprocess.run(
            [sys.executable, str(CHECKER)], cwd=self.root,
            capture_output=True, text=True, encoding="utf-8",
        )

    def test_tracked_and_untracked_quoted_filenames_are_checked(self):
        names = ["normal.md", "中文.md", 'quote".md', "tab\tname.md", "line\nname.md"]
        for tracked in (False, True):
            for name in names:
                with self.subTest(tracked=tracked, name=name):
                    doc = self.root / "docs" / name
                    doc.write_text("[broken](missing.md)\n", encoding="utf-8")
                    if tracked:
                        subprocess.run(["git", "add", "--", str(doc)], cwd=self.root, check=True)
                    result = self.check_links()
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn("missing.md", result.stdout)
                    doc.unlink()
                    if tracked:
                        subprocess.run(["git", "rm", "--cached", "--", str(doc)], cwd=self.root, check=True, capture_output=True)

    def test_percent_encoded_existing_targets(self):
        doc = self.root / "docs" / "source.md"
        for filename, target in [
            ("a b.md", "a%20b.md#section"),
            ("a#b.md", "a%23b.md"),
            ("中文.md", "%E4%B8%AD%E6%96%87.md"),
            ("100%.md", "100%25.md"),
        ]:
            with self.subTest(target=target):
                (self.root / "docs" / filename).write_text("# Target\n", encoding="utf-8")
                doc.write_text(f"[target]({target})\n", encoding="utf-8")
                result = self.check_links()
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_missing_encoded_target_remains_an_error(self):
        (self.root / "docs" / "source.md").write_text("[missing](missing%20file.md)\n", encoding="utf-8")
        result = self.check_links()
        self.assertEqual(result.returncode, 1)
        self.assertIn("missing%20file.md", result.stdout)

    def test_balanced_parentheses_in_links_and_images(self) -> None:
        docs = self.root / "docs"
        (docs / "guide(v2).md").touch()
        (docs / "plot(v2(en)).svg").touch()
        (docs / "source.md").write_text(
            '[guide](guide(v2).md#start "see [example](draft.md)")'
            "![diagram](plot(v2(en)).svg)\n"
            "[encoded](guide%28v2%29.md)\n",
            encoding="utf-8",
        )
        result = self.check_links()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_missing_targets_keep_parentheses_and_fragments(self) -> None:
        (self.root / "docs" / "source.md").write_text(
            '[guide](missing(v1).md#overview "Guide")![chart](chart(v2).svg)\n',
            encoding="utf-8",
        )
        result = self.check_links()
        self.assertEqual(result.returncode, 1)
        self.assertIn("broken link -> missing(v1).md#overview\n", result.stdout)
        self.assertIn("broken link -> chart(v2).svg\n", result.stdout)

    def test_unclosed_destination_does_not_hide_next_link(self) -> None:
        (self.root / "docs" / "source.md").write_text(
            "[incomplete](guide(v2)[later](missing.md)\n", encoding="utf-8"
        )
        result = self.check_links()
        self.assertEqual(result.returncode, 1)
        self.assertIn("broken link -> missing.md", result.stdout)
        self.assertNotIn("guide(v2", result.stdout)

    def test_link_like_text_inside_a_complete_target_is_not_a_link(self) -> None:
        docs = self.root / "docs"
        (docs / "guide[v1](en).md").touch()
        (docs / "source.md").write_text(
            "[guide](guide[v1](en).md)\n"
            "[site](https://example.org/figure[format](v2).png)\n",
            encoding="utf-8",
        )
        result = self.check_links()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_literal_parentheses_do_not_hide_following_links(self) -> None:
        (self.root / "docs" / "source.md").write_text(
            "([anchor](#heading\\(v2)[guide](missing.md))\n"
            "([site](<https://example.org/a\\>b(v2>)[image](lost.svg))\n"
            "[anchor](#heading\\\\(v2)[inside](hidden.md))[next](absent.md)\n",
            encoding="utf-8",
        )
        result = self.check_links()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        for target in ("missing.md", "lost.svg", "absent.md"):
            self.assertIn(f"broken link -> {target}\n", result.stdout)
        self.assertNotIn("hidden.md", result.stdout)

    def test_escaped_parentheses_are_literal_in_paths(self) -> None:
        docs = self.root / "docs"
        (docs / "guide(v2.md").touch()
        (docs / "plot)en.svg").touch()
        (docs / "source.md").write_text(
            '[guide](guide\\(v2.md "Guide")![image](plot\\)en.svg)\n'
            "[missing](missing.md#heading\\(v2)\n",
            encoding="utf-8",
        )
        result = self.check_links()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(result.stdout.count("broken link ->"), 1, result.stdout)
        self.assertIn("broken link -> missing.md#heading\\(v2\n", result.stdout)

    def test_deleted_tracked_files_are_still_skipped(self):
        doc = self.root / "docs" / "deleted.md"
        doc.write_text("[broken](missing.md)\n", encoding="utf-8")
        subprocess.run(["git", "add", "--", str(doc)], cwd=self.root, check=True)
        doc.unlink()
        self.assertEqual(self.check_links().returncode, 0)


if __name__ == "__main__":
    unittest.main()
