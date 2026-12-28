# SPDX-License-Identifier: Apache-2.0
"""Regression tests for single-quoted img[alt] emphasis escaping in crawl_docs.py."""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "others" / "anolisa-guide" / "scripts" / "crawl_docs.py"


class TestCrawlDocsImgAltQuotes(unittest.TestCase):
    def test_single_quoted_img_alt_escapes_emphasis_markers(self) -> None:
        try:
            for pkg in ("requests", "bs4", "markdownify"):
                __import__(pkg)
        except ImportError:
            self.skipTest("requires the crawler dependencies")

        spec = importlib.util.spec_from_file_location("anolisa_crawl_docs_img_alt_quotes", SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        html = (
            '<div class="markdown-body">'
            "<p><img src='https://example.com/a.png' alt='foo \"bar\" *baz* _qux_'></p>"
            "</div>"
        )
        content = mod.extract_markdown(html, "/zh/guide/test")["content"]
        self.assertIn('![foo "bar" \\*baz\\* \\_qux\\_](https://example.com/a.png)', content)


if __name__ == "__main__":
    unittest.main()
