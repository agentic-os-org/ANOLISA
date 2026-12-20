#!/usr/bin/env python3
"""Regression tests for page title extraction in anolisa-guide crawl_docs.py.

Verifies that authored <h1> headings keep spaced hyphens and whitespace around inline
elements such as <code>, while fallback <title> elements strip only Aliyun Help Center
site suffixes and cached Markdown headers stay on a single ATX line.
"""

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

# Avoid writing .pyc files into tracked skill directories (keeps test_raw_packaging clean).
sys.dont_write_bytecode = True

TESTS_DIR = Path(__file__).resolve().parent
SCRIPT = TESTS_DIR.parent / "others" / "anolisa-guide" / "scripts" / "crawl_docs.py"
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from test_crawl_docs import _build_stub_modules, _simple_soup


def _load_crawl_docs():
    with mock.patch.dict(sys.modules, _build_stub_modules()):
        spec = importlib.util.spec_from_file_location("anolisa_crawl_docs_titles_under_test", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module


class CrawlDocsPageTitleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.crawler = _load_crawl_docs()

    def _extract_title(self, html_doc):
        data = self.crawler.extract_markdown(html_doc, "/zh/alinux/faq")
        self.assertIsNotNone(data)
        return data["title"]

    def test_authored_h1_preserves_spaced_hyphens_and_inline_spacing(self):
        cases = (
            ("Release - Linux notes", "Release - Linux notes"),
            ("Step 1 - Pre-check - Final", "Step 1 - Pre-check - Final"),
            ("ANOLISA - Alibaba Cloud Linux 4 - Release Notes", "ANOLISA - Alibaba Cloud Linux 4 - Release Notes"),
            ("Use <code>npm</code> now", "Use npm now"),
            ("<code>npm</code> install <code>-g</code> pkg", "npm install -g pkg"),
            ("<code>--flag</code>=value", "--flag=value"),
            ("<strong>什么是</strong> <strong>ANOLISA</strong><strong>？</strong>", "什么是 ANOLISA？"),
            ('See <a href="/docs"> docs </a> now', "See docs now"),
            ("  Release -\n  <code>Linux</code>\tnotes\u00a0 ", "Release - Linux notes"),
        )
        for heading_html, expected in cases:
            with self.subTest(heading_html=heading_html):
                html_doc = f'<h1>{heading_html}</h1><div class="markdown-body"><p>Body</p></div>'
                self.assertEqual(self._extract_title(html_doc), expected)

    def test_h1_breaks_and_hidden_tags_do_not_mutate_markdown_body(self):
        html_doc = '<div class="markdown-body"><h1>Line 1<br>Line 2<script>bad()</script><style>.x{}</style></h1><p>Body content</p></div>'
        with mock.patch.object(self.crawler, "_convert_guide", return_value="Body content") as convert:
            data = self.crawler.extract_markdown(html_doc, "/zh/alinux/faq")
        self.assertEqual(data["title"], "Line 1 Line 2")
        self.assertIsNotNone(_simple_soup(convert.call_args.args[0]).find("h1").find("br"))

    def test_empty_h1_falls_back_to_next_h1_then_cleaned_title_then_default(self):
        next_h1 = (
            '<head><title>Ignored - Alibaba Cloud Linux</title></head>'
            '<body><h1>   </h1><h1>Release - Linux notes</h1><div class="markdown-body"><p>Body</p></div></body>'
        )
        self.assertEqual(self._extract_title(next_h1), "Release - Linux notes")
        title_cases = (
            ("Release - Linux notes - Alibaba Cloud Linux(Alinux)-阿里云帮助中心", "Release - Linux notes"),
            ("FAQ - Alibaba Cloud Linux(Alinux) - 阿里云帮助中心", "FAQ"),
            ("FAQ_Alibaba Cloud Linux(Alinux)-阿里云帮助中心", "FAQ"),
            ("FAQ - Alibaba Cloud Linux", "FAQ"),
            ("Release - Linux notes - 阿里云帮助中心", "Release - Linux notes"),
            ("Release - Linux notes", "Release - Linux notes"),
            (" - Alibaba Cloud Linux(Alinux)-阿里云帮助中心", "- Alibaba Cloud Linux(Alinux)-阿里云帮助中心"),
        )
        for title_text, expected in title_cases:
            with self.subTest(title_text=title_text):
                html_doc = f'<head><title>{title_text}</title></head><body><h1>  </h1><div class="markdown-body"><p>Body</p></div></body>'
                self.assertEqual(self._extract_title(html_doc), expected)
        self.assertEqual(self._extract_title('<html><body><div class="markdown-body"><p>Body</p></div></body></html>'), "未知标题")

    def test_save_markdown_file_normalizes_multiline_or_blank_titles(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "faq.md"
            payload = {"title": "Release -\n  Linux notes", "full_url": "https://help.aliyun.com/zh/alinux/faq", "last_modified": "2026-05-28T14:44:30+08:00", "content": "Body text"}
            self.crawler.save_markdown_file(payload, target)
            lines = target.read_text(encoding="utf-8").splitlines()
            self.assertEqual(lines[0], "# Release - Linux notes")
            self.assertTrue(lines[2].startswith("> **爬取时间**: "))
            blank_target = Path(tmp) / "blank.md"
            self.crawler.save_markdown_file({**payload, "title": "  \n\t "}, blank_target)
            self.assertEqual(blank_target.read_text(encoding="utf-8").splitlines()[0], "# 未知标题")

    def test_real_beautifulsoup_reproducer_from_issue_13621(self):
        try:
            import bs4
        except ImportError:
            self.skipTest("requires bs4")
        self.assertIs(self.crawler.BeautifulSoup, bs4.BeautifulSoup)
        for raw, expected in (("Release - Linux notes", "Release - Linux notes"), ("Use <code>npm</code> now", "Use npm now")):
            with self.subTest(raw=raw):
                html_doc = f'<h1>{raw}</h1><div class="markdown-body"><p>Body</p></div>'
                self.assertEqual(self._extract_title(html_doc), expected)


if __name__ == "__main__":
    unittest.main()
