"""Guide link and image titles must produce valid Markdown with real markdownify."""

from __future__ import annotations

import contextlib
import io
import sys
import unittest

sys.dont_write_bytecode = True

import test_crawl_docs as support


class CrawlDocsLinkTitleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.crawl_docs = support._load_crawl_docs()
        if not hasattr(cls.crawl_docs.markdownify, "MarkdownConverter"):
            raise unittest.SkipTest("requires real markdownify")

    def _markdown(self, body: str) -> str:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            data = self.crawl_docs.extract_markdown(
                f'<div class="markdown-body">{body}</div>', "/doc"
            )
        self.assertIsNotNone(data, output.getvalue())
        self.assertIsInstance(data["content"], str)
        return data["content"]

    def test_quoted_link_and_image_titles_keep_original_text(self) -> None:
        markdown = self._markdown(
            '<a href="https://example.com/page" '
            'title="say &quot;hi&quot; now">link</a>'
            '<img src="https://example.com/pic.png" title="say &quot;hi&quot;">'
        )
        self.assertIn(r'[link](https://example.com/page "say \"hi\" now")', markdown)
        self.assertIn(r'![](https://example.com/pic.png "say \"hi\"")', markdown)
        self.assertNotIn("%22", markdown)

    def test_literal_character_references_survive_link_and_image_titles(self) -> None:
        for literal in ("&copy;", "&#47;", "&#x22;"):
            with self.subTest(literal=literal):
                title = "Type " + literal.replace("&", "&amp;") + " then A &amp; B"
                markdown = self._markdown(
                    f'<a href="/page" title="{title}">link</a>'
                    f'<img src="/pic" title="{title}" alt="picture">'
                )
                expected = "Type &amp;" + literal[1:] + " then A & B"
                self.assertEqual(markdown.count(f'"{expected}"'), 2, markdown)

    def test_multiline_titles_are_flattened_before_conversion(self) -> None:
        for raw_title, expected_title in (
            ("line one&#10;line two", "line one line two"),
            ("line one&#10;&#10;line two", "line one  line two"),
            ("tab&#9;separated&#13;&#10;lines", "tab separated  lines"),
        ):
            with self.subTest(title=raw_title):
                markdown = self._markdown(
                    f'<a href="https://example.com/page" '
                    f'title="{raw_title}">link</a>'
                )
                self.assertIn(
                    f'[link](https://example.com/page "{expected_title}")',
                    markdown,
                )
                self.assertNotIn("line one\n", markdown)
                self.assertNotIn("&#", markdown)

    def test_backslashes_in_link_and_image_titles_are_escaped(self) -> None:
        for raw_title, expected_title in (
            ("C:\\", r"C:\\"),
            ("C:\\\\", r"C:\\\\"),
            ("C:\\\\\\", r"C:\\\\\\"),
            (r"a\*b", r"a\\*b"),
            (r"a\&quot;b", r"a\\\"b"),
            (r"a\\&quot;b", r"a\\\\\"b"),
            ("line one&#10;line two\\", r"line one line two\\"),
        ):
            with self.subTest(title=raw_title):
                markdown = self._markdown(
                    f'<a href="https://example.com/page" '
                    f'title="{raw_title}">link</a>'
                    f'<img src="https://example.com/pic.png" '
                    f'title="{raw_title}">'
                )
                self.assertIn(
                    f'[link](https://example.com/page "{expected_title}")',
                    markdown,
                )
                self.assertIn(
                    f'![](https://example.com/pic.png "{expected_title}")',
                    markdown,
                )

    def test_titles_are_sanitized_even_for_blank_or_malformed_targets(self) -> None:
        cases = (
            (
                '<a href=" " title="line one&#10;line two\\">link</a>',
                r'[link](  "line one line two\\")',
            ),
            (
                '<a href="http://[::1" title="line one&#13;&#10;line two\\">link</a>',
                r'[link](http://[::1 "line one  line two\\")',
            ),
            (
                '<img src="" alt="pic" title="line one&#10;line two\\">',
                r'![pic]( "line one line two\\")',
            ),
            (
                '<img src="http://[::1" alt="pic" title="line one&#10;line two\\">',
                r'![pic](http://[::1 "line one line two\\")',
            ),
        )
        for html, expected in cases:
            with self.subTest(html=html):
                markdown = self._markdown(f"<p>body {html}</p>")
                self.assertIn(expected, markdown)
                self.assertNotIn("line one\n", markdown)


if __name__ == "__main__":
    unittest.main()
