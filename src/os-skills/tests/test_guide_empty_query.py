"""Offline regression tests for query inheritance in cached guide URLs."""

from __future__ import annotations

import sys
import unittest
from html import escape
from pathlib import Path
from unittest import mock

# Reuse the component's HTML parser and crawler stubs on stdlib-only runs.
TESTS = Path(__file__).resolve().parent
with mock.patch.object(sys, "path", [str(TESTS), *sys.path]):
    import test_crawl_docs as support


PAGE = "https://example.org/docs/start"
FILTERED = PAGE + "?lang=zh"


class GuideEmptyQueryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.crawler = support._load_crawl_docs()

    def assert_targets(
        self,
        reference: str,
        expected: str,
        *,
        head: str = "",
        final_url: str = FILTERED,
    ) -> None:
        """Check both attributes as delivered to the Markdown converter."""
        target = escape(reference, quote=True)
        html = (
            f'{head}<div class="markdown-body">'
            f'<a href="{target}">Reset</a> <img src="{target}" alt="Reset">'
            "</div>"
        )
        with mock.patch.object(self.crawler, "_convert_guide", return_value="ok") as md:
            page = self.crawler.extract_markdown(html, "/faq", final_url=final_url)
        self.assertEqual(page["full_url"], "https://help.aliyun.com/faq")
        body = support._simple_soup(md.call_args.args[0])
        self.assertEqual(body.find("a").get("href"), expected)
        self.assertEqual(body.find("img").get("src"), expected)

    def test_clear_redirect_query_and_replace_old_fragment(self) -> None:
        for reference in ("?", "?#top", "?#", "?#a?b#c"):
            with self.subTest(reference=reference):
                self.assert_targets(
                    reference, PAGE + reference, final_url=FILTERED + "#old"
                )

    def test_missing_and_nonempty_queries(self) -> None:
        for reference, expected in (
            ("#top", FILTERED + "#top"),
            ("#x?", FILTERED + "#x?"),
            ("#?page=2", FILTERED + "#?page=2"),
            ("?page=2", PAGE + "?page=2"),
            ("??", PAGE + "??"),
            ("?next=path?#top", PAGE + "?next=path?#top"),
        ):
            with self.subTest(reference=reference):
                self.assert_targets(reference, expected)

    def test_paths_preserve_only_their_own_query(self) -> None:
        for reference, expected in (
            ("../reset?#top", "https://example.org/reset?#top"),
            ("/reset?", "https://example.org/reset?"),
            ("//cdn.example.org/i?", "https://cdn.example.org/i?"),
            ("https://other.example/a?", "https://other.example/a?"),
            ("https://other.example/a?q=1", "https://other.example/a?q=1"),
            ("next%3F", "https://example.org/docs/next%3F"),
            ("next", "https://example.org/docs/next"),
        ):
            with self.subTest(reference=reference):
                self.assert_targets(reference, expected)

    def test_empty_query_survives_fragment_only_reference(self) -> None:
        self.assert_targets("#top", PAGE + "?#top", final_url=PAGE + "?#old")
        self.assert_targets("?", PAGE + "?", final_url=PAGE + "?")
        self.assert_targets("?#top", PAGE + "?#top", final_url=PAGE)

    def test_first_base_with_href_can_clear_the_redirect_query(self) -> None:
        head = '<base target="_blank"><base href=" ? "><base href="/ignored">'
        self.assert_targets("#top", PAGE + "?#top", head=head)
        self.assert_targets("?q=2", PAGE + "?q=2", head=head)
        self.assert_targets("next", "https://example.org/docs/next", head=head)

    def test_base_path_and_query_resolve_in_two_steps(self) -> None:
        self.assert_targets(
            "#top", "https://example.org/v2?#top", head='<base href="../v2?#old">'
        )
        head = '<base href="/v2?sort=date">'
        self.assert_targets("?", "https://example.org/v2?", head=head)
        self.assert_targets("#top", "https://example.org/v2?sort=date#top", head=head)

    def test_unusable_first_base_still_falls_back_to_final_url(self) -> None:
        for base in ("", "http://[bad/", "data:text/plain,?"):
            with self.subTest(base=base):
                head = f'<base href="{base}"><base href="/ignored?">'
                self.assert_targets("#top", FILTERED + "#top", head=head)
                self.assert_targets("?#top", PAGE + "?#top", head=head)

    def test_whitespace_and_unusable_targets(self) -> None:
        self.assert_targets("  ?#top  ", PAGE + "?#top")
        self.assert_targets("  ?  ", PAGE + "?")
        for target in ("", "   ", "http://[bad/?"):
            with self.subTest(target=target):
                self.assert_targets(target, target)

    def test_markdown_destinations_are_escaped_after_resolution(self) -> None:
        self.assert_targets(
            r"map (1)\file?#large", "<https://example.org/docs/map%20(1)%5Cfile?#large>"
        )

    def test_rendered_table_keeps_reset_link_and_image_in_one_cell(self) -> None:
        if not hasattr(self.crawler.markdownify, "MarkdownConverter"):
            self.skipTest("requires markdownify")
        try:
            from markdown_it import MarkdownIt
        except ImportError:
            self.skipTest("requires markdown-it-py")

        html = (
            '<div class="markdown-body"><table><tr><th>Filters</th></tr>'
            '<tr><td><code>lang</code> <a href="?#one|two">[all]</a> '
            '<img src="?#&amp;copy;" alt="Reset"></td></tr></table></div>'
        )
        page = self.crawler.extract_markdown(html, "/faq", final_url=FILTERED)
        rendered = MarkdownIt().enable("table").render(page["content"])
        body = support._simple_soup(rendered)
        self.assertEqual(len(body.find_all("td")), 1)
        cell = body.find("td")
        self.assertEqual(cell.find("code").get_text(), "lang")
        self.assertEqual(cell.find("a").get_text(), "[all]")
        self.assertEqual(cell.find("a").get("href"), PAGE + "?#one%7Ctwo")
        self.assertEqual(cell.find("img").get("src"), PAGE + "?#&copy;")


if __name__ == "__main__":
    unittest.main()
