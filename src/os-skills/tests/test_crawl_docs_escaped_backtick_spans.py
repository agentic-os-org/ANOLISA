# SPDX-License-Identifier: Apache-2.0
"""Regression tests for inline code spans immediately following an escaped backtick.

Verifies that `_protected_inline_spans()` in `crawl_docs.py` follows CommonMark §6.1
when an odd run of backslashes escapes the first backtick of a multi-backtick run
(for example, ``\\``a**b**c` `` or ``\\```a**b**c`` ``), protecting the real
length-(N - 1) inline code span during heading and link cleanup while preserving:
- normal full-length code spans after an even number of backslashes (``\\\\``code`` ``),
- literal backslashes before closing runs inside already-open code spans, and
- multiline soft-break matching and block-boundary termination.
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
        spec = importlib.util.spec_from_file_location("anolisa_crawl_docs_escaped_backtick_spans", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module


class CrawlDocsEscapedBacktickSpansTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.crawl_docs = _load_crawl_docs()

    def _assert_post_process_pairs(self, cases: List[Tuple[str, str]]) -> None:
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(self.crawl_docs.post_process_markdown(raw), expected)

    def test_heading_cleanup_preserves_inline_code_after_escaped_backtick(self) -> None:
        self._assert_post_process_pairs([
            (r"## \``a**b**c` and **bold**", r"## \``a**b**c` and bold"),
            (r"### \```a**b**c`` and **bold**", r"### \```a**b**c`` and bold"),
            (r"#### \````a**b**c``` and **bold**", r"#### \````a**b**c``` and bold"),
            (r"## \\\``a**b**c` and **bold**", r"## \\\``a**b**c` and bold"),
            (r"## \\\\\``a**b**c` and **bold**", r"## \\\\\``a**b**c` and bold"),
            (r"## \``first**one**` plus \``second**two**` and **outer**", r"## \``first**one**` plus \``second**two**` and outer"),
            (r"## \``a   **b**   c`   and   **extra   spaces**", r"## \``a   **b**   c` and extra spaces"),
            (r"## \```outer `inner**glob**` **keep**`` and **clean**", r"## \```outer `inner**glob**` **keep**`` and clean"),
        ])

    def test_link_cleanup_preserves_inline_code_after_escaped_backtick(self) -> None:
        self._assert_post_process_pairs([
            (r"\``[foo ](https://example.com/in)` and [bar ](https://example.com/out)", r"\``[foo ](https://example.com/in)` and [bar](https://example.com/out)"),
            (r"\```[foo `inner` ](https://example.com/in)`` and [bar ](https://example.com/out)", r"\```[foo `inner` ](https://example.com/in)`` and [bar](https://example.com/out)"),
            (r"\\\``[foo ](https://example.com/odd3)` and [bar ](https://example.com/out)", r"\\\``[foo ](https://example.com/odd3)` and [bar](https://example.com/out)"),
            (r"[label \``code` ](https://example.com/out)", r"[label \``code`](https://example.com/out)"),
            (r"[label \``[inner ](https://example.com/in)` ](https://example.com/out)", r"[label \``[inner ](https://example.com/in)` ](https://example.com/out)"),
            (r"Start \``[one ](https://example.com/1)` mid [fix ](https://example.com/mid) then \``[two ](https://example.com/2)` end [trim ](https://example.com/end)", r"Start \``[one ](https://example.com/1)` mid [fix](https://example.com/mid) then \``[two ](https://example.com/2)` end [trim](https://example.com/end)"),
        ])

    def test_even_backslashes_preserve_normal_full_length_code_spans(self) -> None:
        self._assert_post_process_pairs([
            (r"## \\``a**b**c`` and **bold**", r"## \\``a**b**c`` and bold"),
            (r"## \\\\``a**b**c`` and **bold**", r"## \\\\``a**b**c`` and bold"),
            (r"\\``[keep double ](https://example.com/even)`` and [clean ](https://example.com/out)", r"\\``[keep double ](https://example.com/even)`` and [clean](https://example.com/out)"),
            (r"## \\``unmatched **bold** `keep**code`", r"## \\``unmatched bold `keep**code`"),
            (r"\\``unmatched [clean prose ](https://example.com/p) `keep`", r"\\``unmatched [clean prose](https://example.com/p) `keep`"),
        ])

    def test_literal_backslashes_inside_open_code_spans_follow_commonmark_6_1(self) -> None:
        self._assert_post_process_pairs([
            (r"## `foo\` and **bold**", r"## `foo\` and bold"),
            (r"## ``foo\`` and **bold**", r"## ``foo\`` and bold"),
            (r"``[keep ](https://example.com/in)\`` and [clean ](https://example.com/out)", r"``[keep ](https://example.com/in)\`` and [clean](https://example.com/out)"),
            (r"`foo\``[still in code ](https://example.com/in)` and [clean ](https://example.com/out)", r"`foo\``[still in code ](https://example.com/in)` and [clean](https://example.com/out)"),
            (r"## ``open\`` **strip me** and `keep**me`", r"## ``open\`` strip me and `keep**me`"),
            (r"## \``unmatched-len1\`` and **bold**", r"## \``unmatched-len1\`` and bold"),
        ])

    def test_multiline_escaped_backtick_spans_and_block_boundaries(self) -> None:
        self._assert_post_process_pairs([
            (r"\``line one" + "\n[keep ](https://example.com/multi)` and [clean ](https://example.com/out)", r"\``line one" + "\n[keep ](https://example.com/multi)` and [clean](https://example.com/out)"),
            (r"\```line one" + "\r\n[keep crlf ](https://example.com/crlf)`` and [clean ](https://example.com/out)\r\n", r"\```line one" + "\r\n[keep crlf ](https://example.com/crlf)`` and [clean](https://example.com/out)\r\n"),
            (r"\\\``first line" + "\n[second line ](https://example.com/s)` then [trim ](https://example.com/t)", r"\\\``first line" + "\n[second line ](https://example.com/s)` then [trim](https://example.com/t)"),
            (r"\``unmatched" + "\n\nNext paragraph [clean ](https://example.com/next) and `code`.", r"\``unmatched" + "\n\nNext paragraph [clean](https://example.com/next) and `code`."),
            (r"\``unmatched" + "\n### **Heading** [clean ](https://example.com/h3) `code`", r"\``unmatched" + "\n### Heading [clean](https://example.com/h3) `code`"),
            (r"\``unmatched" + "\n- [clean item ](https://example.com/item) `code`", r"\``unmatched" + "\n- [clean item](https://example.com/item) `code`"),
            (r"\``unmatched" + "\n> [clean quote ](https://example.com/quote) `code`", r"\``unmatched" + "\n> [clean quote](https://example.com/quote) `code`"),
        ])

    def test_protected_inline_spans_exact_offsets_and_extract_markdown_idempotency(self) -> None:
        span_cases = [
            (r"\``a**b**c` tail", [(2, 11)]),
            (r"\```a**b**c`` tail", [(2, 13)]),
            (r"\\\``a**b**c` tail", [(4, 13)]),
            (r"\\``a**b**c`` tail", [(2, 13)]),
            (r"``foo\`` tail", [(0, 8)]),
            (r"`foo\` tail", [(0, 6)]),
        ]
        for sample, expected_spans in span_cases:
            with self.subTest(sample=sample):
                self.assertEqual(list(self.crawl_docs._protected_inline_spans(sample)), expected_spans)

        raw = (
            r"## \``a**b**c` and **Guide** \\``d**e**f``" "\n\n"
            r"Inline \``[keep one ](https://example.com/1)` plus [clean one ](https://example.com/c1) "
            r"and ``[keep bs ](https://example.com/bs)\`` then [clean two ](https://example.com/c2)." "\n\n"
            r"Wrapped \``line1" "\n"
            r"[keep multi ](https://example.com/m)` and [clean three ](https://example.com/c3)." "\n\n"
            r"Broken \``unmatched" "\n\n"
            r"After blank [clean four ](https://example.com/c4) and `tail`." "\n"
        )
        expected = (
            r"## \``a**b**c` and Guide \\``d**e**f``" "\n\n"
            r"Inline \``[keep one ](https://example.com/1)` plus [clean one](https://example.com/c1) "
            r"and ``[keep bs ](https://example.com/bs)\`` then [clean two](https://example.com/c2)." "\n\n"
            r"Wrapped \``line1" "\n"
            r"[keep multi ](https://example.com/m)` and [clean three](https://example.com/c3)." "\n\n"
            r"Broken \``unmatched" "\n\n"
            r"After blank [clean four](https://example.com/c4) and `tail`." "\n"
        )
        once = self.crawl_docs.post_process_markdown(raw)
        self.assertEqual(once, expected)
        self.assertEqual(self.crawl_docs.post_process_markdown(once), expected)
        html = '<html><body><h1>Guide</h1><div class="markdown-body"><p>x</p></div></body></html>'
        with mock.patch.object(self.crawl_docs.markdownify, "markdownify", return_value=raw):
            extracted = self.crawl_docs.extract_markdown(html, "/zh/alinux/faq")
        self.assertIsNotNone(extracted)
        self.assertEqual(extracted["content"], expected)


if __name__ == "__main__":
    unittest.main()
