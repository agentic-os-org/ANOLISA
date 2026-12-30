#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Bare pipes inside a table cell must be escaped so GFM keeps the row intact.

GFM treats "|" as a cell separator even inside a code span, so cell text such
as `/mode approval [recommend|auto|trust]` added extra cells and shifted the
whole table (three rows on the Cosh usage page). Only image URLs were
escaped before.
"""
from __future__ import annotations

import importlib.util
import re
import sys
import types
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "others" / "anolisa-guide" / "scripts" / "crawl_docs.py"
)

HEADER_ROW = (
    '<table><thead><tr><th>Cmd</th><th>Use</th></tr></thead><tbody>'
    "<tr><td><code>/mode</code></td>"
    "<td><code>/mode approval [recommend|auto|trust]</code></td></tr>"
    "</tbody></table>"
)


class _FakeElement:
    def find_parent(self, *args: object, **kwargs: object) -> None:
        return None

    def get(self, *args: object, **kwargs: object) -> None:
        return None


class _FakeMarkdownConverter:
    """Minimal stand-in for markdownify: one line per table row."""

    def __init__(self, **options: object) -> None:
        self.options = options

    def convert(self, html: str) -> str:
        rows = []
        for row in re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.S | re.I):
            cells = []
            for tag, body in re.findall(r"<(t[hd])[^>]*>(.*?)</\1>", row, re.S | re.I):
                text = re.sub(r"<[^>]+>", "", body)
                handler = self.convert_th if tag == "th" else self.convert_td
                cells.append(handler(_FakeElement(), text))
            rows.append("| " + " | ".join(cells) + " |")
        return "\n".join(rows)

    def convert_td(self, el: object, text: str, *args: object, **kwargs: object) -> str:
        return text

    def convert_th(self, el: object, text: str, *args: object, **kwargs: object) -> str:
        return text


def _fake_markdownify_module() -> types.ModuleType:
    module = types.ModuleType("markdownify")
    module.MarkdownConverter = _FakeMarkdownConverter
    module.markdownify = lambda html, **options: _FakeMarkdownConverter(**options).convert(html)
    return module


def _load_module_with_fake_markdownify() -> types.ModuleType:
    saved = {name: sys.modules.get(name) for name in ("markdownify", "requests", "bs4")}
    try:
        sys.modules["markdownify"] = _fake_markdownify_module()
        sys.modules["requests"] = types.ModuleType("requests")
        bs4_stub = types.ModuleType("bs4")
        bs4_stub.BeautifulSoup = object
        sys.modules["bs4"] = bs4_stub
        spec = importlib.util.spec_from_file_location("crawl_docs_cell_pipes", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        for name, original in saved.items():
            if original is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = original


def _bodies(markdown: str) -> dict[int, list[str]]:
    """Group rendered table rows by their cell count (unescaped pipes only)."""
    counts: dict[int, list[str]] = {}
    for line in markdown.splitlines():
        if line.startswith("| "):
            cells = re.split(r"(?<!\\)\|", line.strip())[1:-1]
            counts.setdefault(len(cells), []).append(line)
    return counts


class EscapedCellPipesUnitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = _load_module_with_fake_markdownify()

    def test_bare_pipe_is_escaped(self) -> None:
        self.assertEqual(self.module._escape_cell_pipes("a|b"), "a\\|b")

    def test_already_escaped_pipe_is_left_alone(self) -> None:
        for text, expected in (("a\\|b", "a\\|b"), ("a\\|b|c", "a\\|b\\|c")):
            with self.subTest(text=text):
                self.assertEqual(self.module._escape_cell_pipes(text), expected)

    def test_even_backslashes_before_a_pipe_are_escaped(self) -> None:
        self.assertEqual(self.module._escape_cell_pipes("a\\\\|b"), "a\\\\\\|b")

    def test_code_pipes_need_a_table_escape_after_literal_backslashes(self) -> None:
        for count in range(4):
            with self.subTest(count=count):
                slashes = "\\" * count
                code = f"`` a`b{slashes}|c ``"
                self.assertEqual(
                    self.module._escape_cell_pipes(r"keep\| " + code + " |"),
                    r"keep\| " + code.replace("|", r"\|") + r" \|",
                )

    def test_text_without_pipes_is_unchanged(self) -> None:
        for text in ("", "no pipes", "/mode approval"):
            with self.subTest(text=text):
                self.assertEqual(self.module._escape_cell_pipes(text), text)


class StubbedConversionTests(unittest.TestCase):
    """Drive the real converter gate with a body the image rule does not match."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.module = _load_module_with_fake_markdownify()

    def test_pipe_in_a_code_span_keeps_the_row_cell_count(self) -> None:
        markdown = self.module._convert_guide(HEADER_ROW)
        self.assertIn("recommend\\|auto\\|trust", markdown)
        self.assertEqual(list(_bodies(markdown)), [2], markdown)

    def test_pipe_in_plain_cell_text_is_escaped(self) -> None:
        html = HEADER_ROW.replace(
            "<td><code>/mode approval [recommend|auto|trust]</code></td>",
            "<td>a|b</td>",
        )
        markdown = self.module._convert_guide(html)
        self.assertIn("a\\|b", markdown)
        self.assertEqual(list(_bodies(markdown)), [2], markdown)

    def test_pipe_outside_tables_is_left_untouched(self) -> None:
        markdown = self.module._convert_guide("<p>[recommend|auto|trust]</p>")
        self.assertNotIn("\\|", markdown)


class RealConverterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        saved = sys.modules.get("markdownify")
        try:
            import markdownify  # noqa: F401
        except ImportError:  # pragma: no cover - dependency missing
            raise unittest.SkipTest("markdownify is not installed")
        finally:
            if saved is None:
                sys.modules.pop("markdownify", None)
            else:
                sys.modules["markdownify"] = saved
        crawler = _load_real_module()
        if not hasattr(crawler.markdownify, "MarkdownConverter"):
            raise unittest.SkipTest("markdownify has no MarkdownConverter")
        cls.module = crawler

    def test_grep_patterns_stay_distinct_in_header_and_body(self) -> None:
        markdown = self.module._convert_guide(
            r"<table><tr><th><code>grep 'foo\|bar'</code></th><th>Match</th></tr>"
            r"<tr><td><code>grep 'foo|bar'</code></td><td>literal</td></tr></table>"
        )
        self.assertIn(r"| `grep 'foo\\|bar'` | Match |", markdown)
        self.assertIn(r"| `grep 'foo\|bar'` | literal |", markdown)
        self.assertEqual(list(_bodies(markdown)), [2], markdown)

    def test_cell_pipes_are_escaped_with_the_real_converter(self) -> None:
        markdown = self.module._convert_guide(HEADER_ROW)
        self.assertIn("recommend\\|auto\\|trust", markdown)
        self.assertEqual(list(_bodies(markdown)), [2], markdown)


def _load_real_module() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("crawl_docs_real_pipes", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


if __name__ == "__main__":
    unittest.main()
