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
"""Regression tests for trimming whitespace around HTML href/src targets in crawl_docs.py."""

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
        spec = importlib.util.spec_from_file_location("anolisa_crawl_docs_strip_under_test", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module


class CrawlDocsTargetWhitespaceTests(unittest.TestCase):
    def test_strips_leading_and_trailing_whitespace_in_href_and_src(self) -> None:
        crawler = _load_crawl_docs()
        html = (
            '<div class="markdown-body">'
            '<a id="abs" href=" https://example.com/guide ">Guide</a>'
            '<a id="rel" href=" /zh/alinux/faq ">FAQ</a>'
            '<a id="frag" href="  #sec  ">Section</a>'
            '<a id="blank" href="   ">Blank</a>'
            '<img id="img" src=" /fig (1).png " alt="Fig">'
            "</div>"
        )
        with mock.patch.object(crawler.markdownify, "markdownify", return_value="ok") as md:
            crawler.extract_markdown(html, "/docs/index.html")
        body = _simple_soup(md.call_args.args[0])
        links = {tag.get("id"): tag.get("href") for tag in body.find_all("a")}
        self.assertEqual(links["abs"], "https://example.com/guide")
        self.assertEqual(links["rel"], f"{crawler.BASE_URL}/zh/alinux/faq")
        self.assertEqual(links["frag"], f"{crawler.BASE_URL}/docs/index.html#sec")
        self.assertEqual(links["blank"], "   ")
        self.assertEqual(
            body.find("img").get("src"),
            f"<{crawler.BASE_URL}/fig%20(1).png>",
        )


if __name__ == "__main__":
    unittest.main()
