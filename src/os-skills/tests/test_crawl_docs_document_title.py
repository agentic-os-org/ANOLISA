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
