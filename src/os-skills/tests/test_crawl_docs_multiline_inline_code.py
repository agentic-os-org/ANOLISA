# SPDX-License-Identifier: Apache-2.0
"""Regression tests for multiline inline code spans in crawl_docs.py.

Verifies that `_protected_inline_spans()` matches CommonMark §6.1 backtick code
spans across single soft line breaks within a paragraph (protecting `[label ](url)`
inside wrapped inline code from `_post_process_prose()`), while still terminating
unmatched backtick runs at blank lines and block-level boundaries.
"""

from __future__ import annotations

import importlib.util
import sys
import types
import unittest
from pathlib import Path
from typing import Dict, List, Tuple
from unittest import mock

# Avoid writing .pyc files into tracked skill directories (keeps raw packaging tests clean).
sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "others" / "anolisa-guide" / "scripts" / "crawl_docs.py"


class _StubNode:
    """Minimal BeautifulSoup stand-in for offline extract_markdown() tests."""
    def __init__(self, text: str = "Guide") -> None:
        self._text = text
    def find(self, name=None, attrs=None, class_=None):
        return _StubNode(self._text) if name in ("h1", "title") else (self if name == "div" and class_ == "markdown-body" else None)
    def find_all(self, *_args, **_kwargs): return []
    def get_text(self, strip: bool = False) -> str: return self._text.strip() if strip else self._text
    def get(self, _key: str, default: str = "") -> str: return default
    def __str__(self) -> str: return '<div class="markdown-body"><p>content</p></div>'


def _build_offline_stubs() -> Dict[str, types.ModuleType]:
    stubs: Dict[str, types.ModuleType] = {}
    for mod_name in ("requests", "bs4", "markdownify"):
        if mod_name in sys.modules:
            continue
        try:
            __import__(mod_name)
        except ImportError:
            stub = types.ModuleType(mod_name)
            if mod_name == "bs4":
                stub.BeautifulSoup = lambda _html, _parser="html.parser": _StubNode()
            elif mod_name == "markdownify":
                stub.markdownify = lambda html_text, **_kwargs: html_text
            stubs[mod_name] = stub
    return stubs


def _load_crawl_docs():
    with mock.patch.dict(sys.modules, _build_offline_stubs()):
        spec = importlib.util.spec_from_file_location("anolisa_crawl_docs_multiline_inline_code", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module


class CrawlDocsMultilineInlineCodeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.crawl_docs = _load_crawl_docs()

    def _assert_post_process_pairs(self, cases: List[Tuple[str, str]]) -> None:
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(self.crawl_docs.post_process_markdown(raw), expected)

    def test_single_and_multi_backtick_spans_protect_links_across_soft_breaks(self) -> None:
        self._assert_post_process_pairs([
            ("See `line one\n[keep label ](https://example.com/single)` and [fix prose ](https://example.com/ok).", "See `line one\n[keep label ](https://example.com/single)` and [fix prose](https://example.com/ok)."),
            ("Wrap `part one\n[first ](https://example.com/1)\n[second ](https://example.com/2)` then [clean ](https://example.com/3).", "Wrap `part one\n[first ](https://example.com/1)\n[second ](https://example.com/2)` then [clean](https://example.com/3)."),
            ("Use ``outer `inner`\n[keep double ](https://example.com/double)`` plus [trim ](https://example.com/trim).", "Use ``outer `inner`\n[keep double ](https://example.com/double)`` plus [trim](https://example.com/trim)."),
            ("Run ```triple ``ticks``\n[keep triple ](https://example.com/triple)``` then [trim ](https://example.com/after).", "Run ```triple ``ticks``\n[keep triple ](https://example.com/triple)``` then [trim](https://example.com/after)."),
            ("Keep `wrapped [multiline \n](https://example.com/in-code) link` and normalize [prose \n](https://example.com/prose).", "Keep `wrapped [multiline \n](https://example.com/in-code) link` and normalize [prose](https://example.com/prose)."),
            ("Windows `crlf line\r\n[keep crlf ](https://example.com/crlf)` and [clean crlf ](https://example.com/clean)\r\n", "Windows `crlf line\r\n[keep crlf ](https://example.com/crlf)` and [clean crlf](https://example.com/clean)\r\n"),
        ])

    def test_continuation_lines_without_block_starts_stay_inside_multiline_code(self) -> None:
        self._assert_post_process_pairs([
            ("Run `curl\n-fsSL [keep flag ](https://example.com/flag)` then [fix ](https://example.com/ok).", "Run `curl\n-fsSL [keep flag ](https://example.com/flag)` then [fix](https://example.com/ok)."),
            ("Check `header\n#include [keep hash ](https://example.com/hash)` then [fix ](https://example.com/ok).", "Check `header\n#include [keep hash ](https://example.com/hash)` then [fix](https://example.com/ok)."),
            ("See `release\n2026 [keep year ](https://example.com/year)` then [fix ](https://example.com/ok).", "See `release\n2026 [keep year ](https://example.com/year)` then [fix](https://example.com/ok)."),
            ("Code `indented\n    # not a heading [keep ](https://example.com/indent)` then [fix ](https://example.com/ok).", "Code `indented\n    # not a heading [keep ](https://example.com/indent)` then [fix](https://example.com/ok)."),
            ("- Item with `multiline\n  [keep item code ](https://example.com/list)` and [fix item ](https://example.com/item).", "- Item with `multiline\n  [keep item code ](https://example.com/list)` and [fix item](https://example.com/item)."),
            ("1. Step with `multiline\n   [keep step code ](https://example.com/step)` and [fix step ](https://example.com/fix).", "1. Step with `multiline\n   [keep step code ](https://example.com/step)` and [fix step](https://example.com/fix)."),
        ])

    def test_unmatched_backticks_stop_at_blank_lines_and_block_boundaries(self) -> None:
        self._assert_post_process_pairs([
            ("Para one `unmatched\n\nPara two [clean blank ](https://example.com/b) and `code`.", "Para one `unmatched\n\nPara two [clean blank](https://example.com/b) and `code`."),
            ("Para one `unmatched\n   \t \nPara two [clean ws ](https://example.com/ws) and `code`.", "Para one `unmatched\n   \t \nPara two [clean ws](https://example.com/ws) and `code`."),
            ("Para `unmatched\n### **Heading** [clean h3 ](https://example.com/h3) `code`", "Para `unmatched\n### Heading [clean h3](https://example.com/h3) `code`"),
            ("Para `unmatched\n##\n[clean after empty heading ](https://example.com/eh) `code`", "Para `unmatched\n##\n[clean after empty heading](https://example.com/eh) `code`"),
            ("## **Title** `unmatched\nBody [clean after heading ](https://example.com/ah) `code`", "## Title `unmatched\nBody [clean after heading](https://example.com/ah) `code`"),
            ("Para `unmatched\n- [clean bullet dash ](https://example.com/dash) `code`", "Para `unmatched\n- [clean bullet dash](https://example.com/dash) `code`"),
            ("Para `unmatched\n* [clean bullet star ](https://example.com/star) `code`", "Para `unmatched\n* [clean bullet star](https://example.com/star) `code`"),
            ("Para `unmatched\n+ [clean bullet plus ](https://example.com/plus) `code`", "Para `unmatched\n+ [clean bullet plus](https://example.com/plus) `code`"),
            ("Para `unmatched\n1. [clean ordered dot ](https://example.com/dot) `code`", "Para `unmatched\n1. [clean ordered dot](https://example.com/dot) `code`"),
            ("Para `unmatched\n2) [clean ordered paren ](https://example.com/paren) `code`", "Para `unmatched\n2) [clean ordered paren](https://example.com/paren) `code`"),
            ("Para `unmatched\n> [clean quote ](https://example.com/quote) `code`", "Para `unmatched\n> [clean quote](https://example.com/quote) `code`"),
            ("> First `unmatched\n>\n> Second [clean blockquote ](https://example.com/bq) `code`", "> First `unmatched\n>\n> Second [clean blockquote](https://example.com/bq) `code`"),
            ("Para `unmatched\n---\n[clean after hr ](https://example.com/hr) `code`", "Para `unmatched\n---\n[clean after hr](https://example.com/hr) `code`"),
            ("Para `unmatched\n***\n[clean after stars ](https://example.com/stars) `code`", "Para `unmatched\n***\n[clean after stars](https://example.com/stars) `code`"),
            ("Para `unmatched\n===\n[clean after setext ](https://example.com/eq) `code`", "Para `unmatched\n===\n[clean after setext](https://example.com/eq) `code`"),
            ("- First `unmatched\n  - Nested [clean nested ](https://example.com/nested) `code`", "- First `unmatched\n  - Nested [clean nested](https://example.com/nested) `code`"),
        ])

    def test_backslashes_link_targets_and_nested_code_labels_interact_cleanly(self) -> None:
        self._assert_post_process_pairs([
            (r"Escaped \` before `line1" + "\n[keep ](https://example.com/esc)` and [fix ](https://example.com/ok)", r"Escaped \` before `line1" + "\n[keep ](https://example.com/esc)` and [fix](https://example.com/ok)"),
            (r"Literal `line1" + "\n[keep ](https://example.com/bs)\\` and [fix ](https://example.com/ok)", r"Literal `line1" + "\n[keep ](https://example.com/bs)\\` and [fix](https://example.com/ok)"),
            ("[Read `wrapped\ncode` ](https://example.com/label) and [keep\\ ](https://example.com/odd)", "[Read `wrapped\ncode`](https://example.com/label) and [keep\\ ](https://example.com/odd)"),
            ("[ref](https://example.com/a`b)\n`wrapped\n[keep ](https://example.com/c)` and [fix ](https://example.com/d)", "[ref](https://example.com/a`b)\n`wrapped\n[keep ](https://example.com/c)` and [fix](https://example.com/d)"),
        ])

    def test_protected_spans_helper_and_extract_markdown_idempotency(self) -> None:
        sample = "See `open\n[stay ](https://example.com/in)` end"
        spans = list(self.crawl_docs._protected_inline_spans(sample))
        self.assertEqual(spans, [(sample.index("`"), sample.rindex("`") + 1)])
        self.assertFalse(self.crawl_docs._is_inline_code_boundary("a\nb", 1))
        self.assertTrue(self.crawl_docs._is_inline_code_boundary("a\n\nb", 1))
        self.assertTrue(self.crawl_docs._is_inline_code_boundary("## h\nb", 4))
        raw = (
            "## **Overview**\n\n"
            "Run `echo\n[keep ](https://example.com/code)` with [docs ](https://example.com/docs) "
            r"and \[lit ](https://example.com/lit)." "\n\n"
            "Unmatched `backtick\n\n"
            "- [item ](https://example.com/item) and `tail`\n"
        )
        expected = (
            "## Overview\n\n"
            "Run `echo\n[keep ](https://example.com/code)` with [docs](https://example.com/docs) "
            r"and \[lit ](https://example.com/lit)." "\n\n"
            "Unmatched `backtick\n"
            "- [item](https://example.com/item) and `tail`\n"
        )
        once = self.crawl_docs.post_process_markdown(raw)
        self.assertEqual(once, expected)
        self.assertEqual(self.crawl_docs.post_process_markdown(once), expected)
        html = '<html><body><h1>Guide</h1><div class="markdown-body"><p>x</p></div></body></html>'
        with mock.patch.object(self.crawl_docs.markdownify, "markdownify", return_value=raw):
            extracted = self.crawl_docs.extract_markdown(html, "/zh/alinux/faq")
        self.assertIsNotNone(extracted)
        self.assertEqual(extracted["content"], expected)

    def test_escaped_backtick_multiline_code_spans_respect_soft_breaks_and_boundaries(self) -> None:
        self._assert_post_process_pairs([
            (
                r"Prefix \``wrapped" + "\n[keep in code ](https://example.com/keep)` and [fix ](https://example.com/fix)",
                r"Prefix \``wrapped" + "\n[keep in code ](https://example.com/keep)` and [fix](https://example.com/fix)",
            ),
            (
                r"- Item \```wrapped `inner`" + "\n  [keep list code ](https://example.com/list)`` and [fix ](https://example.com/fix)",
                r"- Item \```wrapped `inner`" + "\n  [keep list code ](https://example.com/list)`` and [fix](https://example.com/fix)",
            ),
            (
                r"Even \\``wrapped" + "\n[keep even ](https://example.com/even)`` and [fix ](https://example.com/fix)",
                r"Even \\``wrapped" + "\n[keep even ](https://example.com/even)`` and [fix](https://example.com/fix)",
            ),
            (
                r"Unmatched \``wrapped" + "\n\nNext para [fix after blank ](https://example.com/b) and `tail`",
                r"Unmatched \``wrapped" + "\n\nNext para [fix after blank](https://example.com/b) and `tail`",
            ),
        ])


if __name__ == "__main__":
    unittest.main()
