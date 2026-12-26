# Copyright 2026 Alibaba Cloud Linux Team
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Regression tests for image-only paragraphs in table cells in crawl_docs.py."""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

TESTS_DIR = Path(__file__).resolve().parent
SCRIPT = TESTS_DIR.parent / "others" / "anolisa-guide" / "scripts" / "crawl_docs.py"

if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from test_crawl_docs import _build_stub_modules, _simple_soup


def _load_crawl_docs():
    with mock.patch.dict(sys.modules, _build_stub_modules()):
        spec = importlib.util.spec_from_file_location("anolisa_crawl_docs_imgpara_under_test", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module


class CrawlDocsCellImageParagraphTests(unittest.TestCase):
    def test_separates_image_only_paragraphs_in_table_cells(self) -> None:
        crawler = _load_crawl_docs()
        html = (
            '<div class="markdown-body"><table><tr>'
            '<td id="img_then_text"><p><img src="a.png" alt="Fig"></p><p>Caption</p></td>'
            '<td id="text_then_img"><p>Intro</p><p><img src="b.png" alt="Fig2"></p></td>'
            '<td id="img_then_img"><p><a href="/doc"><img src="c.png"></a></p>'
            '<p><img src="d.png"></p></td>'
            '<td id="no_src_img"><p>First</p><p><img alt="decorative"></p><p>Second</p></td>'
            "</tr></table></div>"
        )
        soup = _simple_soup(html)
        crawler._separate_cell_paragraphs(soup)
        cells = {cell.get("id"): str(cell) for cell in soup.find_all("td")}
        self.assertEqual(cells["img_then_text"].count("&lt;br&gt;"), 1)
        self.assertEqual(cells["text_then_img"].count("&lt;br&gt;"), 1)
        self.assertEqual(cells["img_then_img"].count("&lt;br&gt;"), 1)
        self.assertEqual(cells["no_src_img"].count("&lt;br&gt;"), 1)

    def test_extract_markdown_preserves_br_between_table_image_and_caption(self) -> None:
        crawler = _load_crawl_docs()
        html = (
            '<div class="markdown-body"><table><tr>'
            '<td><p><img src="a.png" alt="Fig"></p><p>Caption</p></td>'
            "</tr></table></div>"
        )
        with mock.patch.object(crawler, "_convert_guide", return_value="ok") as convert:
            crawler.extract_markdown(html, "/docs/index.html")
        converted_html = convert.call_args.args[0]
        self.assertIn("&lt;br&gt;<p>Caption</p>", converted_html)


if __name__ == "__main__":
    unittest.main()
