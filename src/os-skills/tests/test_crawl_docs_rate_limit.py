# Copyright 2026 Alibaba Cloud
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

"""Unit tests verifying crawl_all_docs() rate-limits failed requests too."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_crawl_docs as support


class CrawlDocsRateLimitTests(unittest.TestCase):
    def test_crawl_all_docs_sleeps_between_failed_requests(self) -> None:
        crawl_docs = support._load_crawl_docs()
        sleeps: list[float] = []
        sample_urls = [
            ("doc1", "/doc1"),
            ("doc2", "/doc2"),
            ("doc3", "/doc3"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            with (
                patch.object(crawl_docs, "DOC_URLS", sample_urls),
                patch.object(crawl_docs, "get_page_content", return_value=None),
                patch.object(crawl_docs.time, "sleep", side_effect=sleeps.append),
            ):
                summary = crawl_docs.crawl_all_docs(Path(tmp))
        self.assertEqual(summary["failed_count"], 3)
        self.assertEqual(sleeps, [0.5, 0.5])


if __name__ == "__main__":
    unittest.main()
