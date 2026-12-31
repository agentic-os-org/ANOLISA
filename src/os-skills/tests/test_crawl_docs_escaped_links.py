# SPDX-License-Identifier: Apache-2.0
"""Regression tests for escaped link labels and literal brackets in crawl_docs.py.

Verifies that `_post_process_prose()` / `_clean_links()` leaves Markdown link
labels ending in an odd number of backslashes before whitespace unchanged so
removing whitespace never turns `\\` + `]` into an escaped `\\]`, and leaves
escaped literal opening brackets (`\\[... ](url)`) untouched while normalizing
even-backslash pairs (`[foo\\\\ ](url)` and `\\\\[bar ](url)`).
"""

from __future__ import annotations

import importlib.util
import sys
import types
import unittest
from pathlib import Path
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


def _build_offline_stubs() -> dict[str, types.ModuleType]:
    stubs: dict[str, types.ModuleType] = {}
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
        spec = importlib.util.spec_from_file_location("anolisa_crawl_docs_escaped_links", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module


class CrawlDocsEscapedLinksTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.crawl_docs = _load_crawl_docs()

    def _assert_post_process_pairs(self, cases: list[tuple[str, str]]) -> None:
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(self.crawl_docs.post_process_markdown(raw), expected)

    def test_trailing_backslashes_helper_boundaries(self) -> None:
        helper = self.crawl_docs._trailing_backslashes
        for text, end, expected in (
            ("", 0, 0), ("abc", 0, 0), ("abc", 3, 0), ("\\abc", 1, 1),
            ("foo\\\\", 5, 2), ("foo\\\\\\", 6, 3), (r"[\\ ](url)", 3, 2), (r"\\\[bar ](url)", 3, 3),
        ):
            with self.subTest(text=text, end=end):
                self.assertEqual(helper(text, end), expected)

    def test_odd_trailing_backslashes_in_link_label_are_preserved(self) -> None:
        preserved = [
            r"[foo\ ](https://example.com/one-backslash-before-space)",
            r"[foo\\\ ](https://example.com/three-backslashes-before-space)",
            r"[foo\\\\\ ](https://example.com/five-backslashes-before-space)",
            r"[\ ](https://example.com/single-backslash-only-label)",
            r"[\\\ ](https://example.com/triple-backslash-only-label)",
            "[foo\\ \t ](https://example.com/tabs-and-spaces-after-backslash)",
            "[foo\\\n](https://example.com/newline-directly-after-backslash)",
            "[foo\\ \n ](https://example.com/space-and-newline-after-backslash)",
            r"![diagram\ ](https://example.com/diagram-odd-backslash.png)",
            r"Prefix [Windows C:\ ](https://example.com/windows-root-path) suffix.",
        ]
        self._assert_post_process_pairs([(sample, sample) for sample in preserved])

    def test_even_trailing_backslashes_in_link_label_are_normalized(self) -> None:
        self._assert_post_process_pairs([
            (r"[foo\\ ](https://example.com/two-backslashes)", r"[foo\\](https://example.com/two-backslashes)"),
            (r"[foo\\\\ ](https://example.com/four-backslashes)", r"[foo\\\\](https://example.com/four-backslashes)"),
            (r"[foo\\\\\\ ](https://example.com/six-backslashes)", r"[foo\\\\\\](https://example.com/six-backslashes)"),
            (r"[\\ ](https://example.com/only-two-backslashes)", r"[\\](https://example.com/only-two-backslashes)"),
            ("[foo\\\\ \t ](https://example.com/even-backslash-tabs)", r"[foo\\](https://example.com/even-backslash-tabs)"),
            ("[foo\\\\\n](https://example.com/even-backslash-newline)", r"[foo\\](https://example.com/even-backslash-newline)"),
            (r"![diagram\\ ](https://example.com/diagram-even-backslash.png)", r"![diagram\\](https://example.com/diagram-even-backslash.png)"),
            (r"[`C:\` ](https://example.com/inline-code-ending-in-backslash)", r"[`C:\`](https://example.com/inline-code-ending-in-backslash)"),
        ])

    def test_odd_leading_backslashes_before_bracket_are_preserved(self) -> None:
        preserved = [
            r"\[bar ](https://example.com/escaped-opening-bracket-one)",
            r"\\\[bar ](https://example.com/escaped-opening-bracket-three)",
            r"\\\\\[bar ](https://example.com/escaped-opening-bracket-five)",
            r"\[bar\ ](https://example.com/odd-leading-and-odd-trailing)",
            r"\[bar\\ ](https://example.com/odd-leading-and-even-trailing)",
            "\\[bar \t ](https://example.com/escaped-bracket-tabs-and-spaces)",
            "\\[bar \n](https://example.com/escaped-bracket-trailing-newline)",
            r"!\[alt ](https://example.com/escaped-image-opening-bracket.png)",
            r"Text before \[literal bracket ](https://example.com/prose-bracket) and after.",
        ]
        self._assert_post_process_pairs([(sample, sample) for sample in preserved])

    def test_even_leading_backslashes_before_bracket_follow_label_parity(self) -> None:
        self._assert_post_process_pairs([
            (r"\\[bar ](https://example.com/even-leading-two)", r"\\[bar](https://example.com/even-leading-two)"),
            (r"\\\\[bar ](https://example.com/even-leading-four)", r"\\\\[bar](https://example.com/even-leading-four)"),
            (r"\\[foo\\ ](https://example.com/even-leading-even-trailing)", r"\\[foo\\](https://example.com/even-leading-even-trailing)"),
            (r"\\\\[foo\\\\ ](https://example.com/four-leading-four-trailing)", r"\\\\[foo\\\\](https://example.com/four-leading-four-trailing)"),
            (r"\\[foo\ ](https://example.com/even-leading-odd-trailing)", r"\\[foo\ ](https://example.com/even-leading-odd-trailing)"),
            (r"\\\\[foo\\\ ](https://example.com/four-leading-three-trailing)", r"\\\\[foo\\\ ](https://example.com/four-leading-three-trailing)"),
            (r"\![alt ](https://example.com/escaped-exclamation-before-real-link)", r"\![alt](https://example.com/escaped-exclamation-before-real-link)"),
        ])

    def test_combined_line_and_extract_markdown_preserve_escaped_links_and_idempotency(self) -> None:
        raw = (
            r'## **Guide** \[lit ](https://example.com/1) [odd\ ](https://example.com/2) '
            r'[even\\ ](https://example.com/3) \\[ok ](https://example.com/4) '
            r'`[inline ](https://example.com/5)` '
            r'[titled ](https://example.com/6 "keep [inner ](https://example.com/inner)") '
            r'\\\[lit3 ](https://example.com/7) [tail ](https://example.com/8)'
        )
        expected = (
            r'## Guide \[lit ](https://example.com/1) [odd\ ](https://example.com/2) '
            r'[even\\](https://example.com/3) \\[ok](https://example.com/4) '
            r'`[inline ](https://example.com/5)` '
            r'[titled](https://example.com/6 "keep [inner ](https://example.com/inner)") '
            r'\\\[lit3 ](https://example.com/7) [tail](https://example.com/8)'
        )
        once = self.crawl_docs.post_process_markdown(raw)
        self.assertEqual(once, expected)
        self.assertEqual(self.crawl_docs.post_process_markdown(once), expected)
        html = '<html><body><h1>Guide</h1><div class="markdown-body"><p>x</p></div></body></html>'
        with mock.patch.object(self.crawl_docs.markdownify, "markdownify", return_value=raw):
            extracted = self.crawl_docs.extract_markdown(html, "/zh/alinux/faq")
        self.assertIsNotNone(extracted)
        self.assertEqual(extracted["content"], expected)

    def test_escaped_backtick_before_inline_code_interacts_with_escaped_links(self) -> None:
        self._assert_post_process_pairs([
            (
                r"\``[inside ](https://example.com/in)` \[lit ](https://example.com/lit) "
                r"[odd\ ](https://example.com/odd) [even\\ ](https://example.com/even)",
                r"\``[inside ](https://example.com/in)` \[lit ](https://example.com/lit) "
                r"[odd\ ](https://example.com/odd) [even\\](https://example.com/even)",
            ),
            (
                r"\\\```[inside `tick` ](https://example.com/in)`` \\[ok ](https://example.com/ok)",
                r"\\\```[inside `tick` ](https://example.com/in)`` \\[ok](https://example.com/ok)",
            ),
            (
                r"\\``[even bs code ](https://example.com/code)`` and [trim ](https://example.com/trim)",
                r"\\``[even bs code ](https://example.com/code)`` and [trim](https://example.com/trim)",
            ),
            (
                r"``[literal closer ](https://example.com/close)\`` and [trim ](https://example.com/trim)",
                r"``[literal closer ](https://example.com/close)\`` and [trim](https://example.com/trim)",
            ),
        ])


if __name__ == "__main__":
    unittest.main()
