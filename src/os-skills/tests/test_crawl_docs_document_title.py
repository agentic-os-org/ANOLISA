"""Regression tests for the document title in crawl_docs.py.

`extract_markdown()` must return the page title, not the title attribute of
the last link or image it sanitizes, and `save_markdown_file()` must refuse
to write a blank or missing title as the cache heading.
"""

from __future__ import annotations

import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

import test_crawl_docs as support


class CrawlDocsDocumentTitleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.crawl_docs = support._load_crawl_docs()

    def _extract(self, html: str) -> dict:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            data = self.crawl_docs.extract_markdown(html, "/zh/alinux/faq")
        self.assertIsNotNone(data, output.getvalue())
        return data

    def test_cached_title_prefers_the_selected_article_heading(self) -> None:
        for container in ("markdown-body", "doc-content"):
            with self.subTest(container=container):
                data = self._extract(
                    "<header><h1>Portal</h1></header>"
                    f'<div class="{container}"><nav><h1>Menu</h1></nav>'
                    "<h1> </h1><h1>Install<br><em>ANOLISA</em></h1><h1>Later</h1></div>"
                )
                self.assertEqual(data["title"], "Install ANOLISA")

    def test_removed_navigation_does_not_supply_the_title(self) -> None:
        data = self._extract(
            "<title>Guide - Site</title>"
            '<div class="markdown-body"><nav><h1>Menu</h1></nav>Steps</div>'
        )
        self.assertEqual(data["title"], "Guide")

    def test_heading_breaks_separate_words_in_the_saved_title(self) -> None:
        data = self._extract(
            '<h1><span>ANO</span>LISA<br>Quick <em>start<br/>guide</em></h1>'
            '<div class="markdown-body">Install</div>'
        )
        self.assertEqual(data["title"], "ANOLISA Quick start guide")
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "guide.md"
            self.crawl_docs.save_markdown_file(data, target)
            heading = target.read_text(encoding="utf-8").splitlines()[0]
            self.assertEqual(heading, "# ANOLISA Quick start guide")

    def test_break_only_heading_still_falls_back_to_page_title(self) -> None:
        data = self._extract(
            "<title>Install - Site</title><h1><br></h1>"
            '<div class="markdown-body">Run</div>'
        )
        self.assertEqual(data["title"], "Install")

    def test_link_and_image_titles_do_not_replace_document_title(self) -> None:
        html_doc = (
            "<html><head><title>Guide - Alibaba Cloud Linux</title></head>"
            "<body><h1>Release notes</h1><div class=\"markdown-body\">"
            '<p>See <a href="/docs" title="link title">the docs</a>.</p>'
            '<p><img src="/pic.png" alt="pic"></p>'
            "</div></body></html>"
        )
        data = self._extract(html_doc)
        self.assertEqual(data["title"], "Release notes")
        self.assertIn("the docs", data["content"])

    def test_page_without_h1_keeps_head_title_when_body_has_links(self) -> None:
        html_doc = (
            "<html><head><title>Guide - Alibaba Cloud Linux</title></head>"
            "<body><div class=\"markdown-body\">"
            '<p><a href="/docs" title="link title">the docs</a></p>'
            "</div></body></html>"
        )
        self.assertEqual(self._extract(html_doc)["title"], "Guide")

    def test_save_markdown_file_rejects_missing_or_blank_title(self) -> None:
        base = {
            "full_url": "https://help.aliyun.com/zh/alinux/faq",
            "last_modified": "",
            "content": "Body.",
        }
        for title in (None, "", "   ", 7):
            with self.subTest(title=title), tempfile.TemporaryDirectory() as tmp:
                target = Path(tmp) / "faq.md"
                target.write_text("# Ready\n\nKeep\n", encoding="utf-8")
                data = dict(base)
                if title is not None:
                    data["title"] = title
                with self.assertRaises(ValueError):
                    self.crawl_docs.save_markdown_file(data, target)
                self.assertEqual(target.read_text(encoding="utf-8"), "# Ready\n\nKeep\n")

    def test_saved_page_uses_document_title_after_link_sanitizing(self) -> None:
        html_doc = (
            "<html><head><title>Guide - Alibaba Cloud Linux</title></head>"
            "<body><h1>Release notes</h1><div class=\"markdown-body\">"
            '<p>See <a href="/docs" title="link title">the docs</a>.</p>'
            "</div></body></html>"
        )
        data = self._extract(html_doc)
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "faq.md"
            self.crawl_docs.save_markdown_file(data, target)
            first_line = target.read_text(encoding="utf-8").splitlines()[0]
        self.assertEqual(first_line, "# Release notes")

    def test_empty_h1_falls_back_to_next_h1_or_head_title(self) -> None:
        html_with_second_h1 = (
            "<html><head><title>Head Title - Alibaba Cloud Linux</title></head>"
            '<body><h1><img src="/logo.png" alt="logo"></h1>'
            "<h1>Actual Heading</h1>"
            '<div class="markdown-body"><p>Body.</p></div></body></html>'
        )
        self.assertEqual(self._extract(html_with_second_h1)["title"], "Actual Heading")

        html_with_only_empty_h1 = (
            "<html><head><title>Guide Title - Alibaba Cloud Linux</title></head>"
            "<body><h1>   \n\t </h1>"
            '<div class="markdown-body"><p>Body.</p></div></body></html>'
        )
        data = self._extract(html_with_only_empty_h1)
        self.assertEqual(data["title"], "Guide Title")
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "faq.md"
            self.crawl_docs.save_markdown_file(data, target)
            self.assertEqual(
                target.read_text(encoding="utf-8").splitlines()[0], "# Guide Title"
            )

    def test_blank_or_suffix_only_head_title_falls_back_to_default(self) -> None:
        for raw_title in ("", "   \n ", " - Alibaba Cloud Linux(Alinux)-阿里云帮助中心"):
            with self.subTest(raw_title=raw_title):
                html_doc = (
                    f"<html><head><title>{raw_title}</title></head>"
                    '<body><div class="markdown-body"><p>Body.</p></div></body></html>'
                )
                data = self._extract(html_doc)
                self.assertEqual(data["title"], "未知标题")
                with tempfile.TemporaryDirectory() as tmp:
                    target = Path(tmp) / "faq.md"
                    self.crawl_docs.save_markdown_file(data, target)
                    self.assertEqual(
                        target.read_text(encoding="utf-8").splitlines()[0],
                        "# 未知标题",
                    )

    def test_multiline_head_title_collapses_whitespace_to_single_line(self) -> None:
        html_doc = (
            "<html><head><title>\n  Release\n  Notes\n  - Alibaba Cloud Linux\n</title></head>"
            '<body><div class="markdown-body"><p>Body.</p></div></body></html>'
        )
        data = self._extract(html_doc)
        self.assertEqual(data["title"], "Release Notes")
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "faq.md"
            self.crawl_docs.save_markdown_file(data, target)
            lines = target.read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines[0], "# Release Notes")
        self.assertEqual(lines[1], "")
        self.assertTrue(lines[2].startswith("> **爬取时间**: "))


class CrawlDocsDocumentTitleMarkdownTests(unittest.TestCase):
    """Title checks that need the real markdownify converter."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.crawl_docs = support._load_crawl_docs()
        if not hasattr(cls.crawl_docs.markdownify, "MarkdownConverter"):
            raise unittest.SkipTest("requires real markdownify")

    def _extract(self, html: str) -> dict:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            data = self.crawl_docs.extract_markdown(html, "/zh/alinux/faq")
        self.assertIsNotNone(data, output.getvalue())
        return data

    def test_link_title_is_still_sanitized_and_rendered(self) -> None:
        html_doc = (
            "<html><head><title>Guide - Alibaba Cloud Linux</title></head>"
            "<body><h1>Release notes</h1><div class=\"markdown-body\">"
            '<p><a href="/docs" title="line one&#10;&#10;line two">the docs</a></p>'
            "</div></body></html>"
        )
        data = self._extract(html_doc)
        self.assertEqual(data["title"], "Release notes")
        self.assertIn('"line one  line two"', data["content"])
        self.assertNotIn("line one\n", data["content"])


if __name__ == "__main__":
    unittest.main()
