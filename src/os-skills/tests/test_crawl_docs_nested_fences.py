#!/usr/bin/env python3
"""Regression tests for fenced code blocks nested in blockquotes and list items.

`post_process_markdown()` only recognized fence markers at the top level, so a
fence inside a blockquote (`> ``` `) or at the start of a list item (`- ``` `)
was treated as prose. Link-label cleanup then rewrote code inside those blocks,
and the closing fence of a list-item block opened a new fence that skipped
cleanup for the rest of the document.
"""

from __future__ import annotations

import importlib.util
import sys
import types
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "others"
    / "anolisa-guide"
    / "scripts"
    / "crawl_docs.py"
)


def _load(name: str):
    injected = {}
    for mod_name, attrs in (("markdownify", {}), ("requests", {}), ("bs4", {"BeautifulSoup": object})):
        if mod_name not in sys.modules:
            stub = types.ModuleType(mod_name)
            stub.__dict__.update(attrs)
            sys.modules[mod_name] = stub
            injected[mod_name] = stub
    try:
        spec = importlib.util.spec_from_file_location(name, SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        for mod_name in injected:
            sys.modules.pop(mod_name, None)


class TestCrawlDocsNestedFences(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.crawl_docs = _load("anolisa_crawl_docs_nested_fences")

    def test_container_fences_keep_code_and_clean_following_prose(self) -> None:
        cases = [
            ("> ```bash", "> "),
            ("- ```bash", "  "),
            ("   - ```bash", "      "),
            ("1. ```bash", "   "),
            ("> - ```bash", ">   "),
            (">   - ```bash", ">      "),
            ("- > ```bash", "  > "),
            ("- - ```bash", "    "),
        ]
        for opener, indent in cases:
            with self.subTest(opener=opener):
                raw = (
                    f"{opener}\n"
                    f"{indent}echo '[keep ](https://example.com/code)'\n"
                    f"{indent}```\n\n"
                    "Prose [trim ](https://example.com/prose)\n"
                )
                expected = (
                    f"{opener}\n"
                    f"{indent}echo '[keep ](https://example.com/code)'\n"
                    f"{indent}```\n\n"
                    "Prose [trim](https://example.com/prose)\n"
                )
                self.assertEqual(self.crawl_docs.post_process_markdown(raw), expected)

    def test_top_level_fence_keeps_container_like_lines_as_code(self) -> None:
        for inner in ("> ```", "- ```"):
            with self.subTest(inner=inner):
                raw = (
                    "```\n"
                    f"{inner}\n"
                    "[keep ](https://example.com/code)\n"
                    "```\n\n"
                    "Prose [trim ](https://example.com/prose)\n"
                )
                expected = (
                    "```\n"
                    f"{inner}\n"
                    "[keep ](https://example.com/code)\n"
                    "```\n\n"
                    "Prose [trim](https://example.com/prose)\n"
                )
                self.assertEqual(self.crawl_docs.post_process_markdown(raw), expected)

    def test_extract_markdown_preserves_nested_fences_end_to_end(self) -> None:
        try:
            for package in ("markdownify", "requests", "bs4"):
                __import__(package)
        except ImportError:
            self.skipTest("requires the crawler dependencies")
        crawler = _load("anolisa_crawl_docs_nested_fences_real")
        cases = [
            (
                "<blockquote><pre><code>echo '[keep ](https://example.com/code)'\n</code></pre></blockquote>",
                "> ```\n> echo '[keep ](https://example.com/code)'\n> ```",
            ),
            (
                "<ul><li><pre><code>echo '[keep ](https://example.com/code)'\n</code></pre></li></ul>",
                "- ```\n  echo '[keep ](https://example.com/code)'\n  ```",
            ),
        ]
        for body, expected_block in cases:
            with self.subTest(body=body[:20]):
                page = (
                    f'<div class="markdown-body">{body}'
                    "<p>Prose [trim ](https://example.com/prose)</p></div>"
                )
                content = crawler.extract_markdown(page, "/zh/alinux/faq")["content"]
                self.assertIn(expected_block, content)
                self.assertIn("Prose [trim](https://example.com/prose)", content)


if __name__ == "__main__":
    unittest.main()
