#!/usr/bin/env python3
"""Regression tests for fenced code blocks and brackets in crawl_docs.py."""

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


def _load_crawl_docs():
    injected = {}
    for mod_name, attrs in (
        ("markdownify", {}),
        ("requests", {}),
        ("bs4", {"BeautifulSoup": object}),
    ):
        if mod_name not in sys.modules:
            stub = types.ModuleType(mod_name)
            for key, val in attrs.items():
                setattr(stub, key, val)
            sys.modules[mod_name] = stub
            injected[mod_name] = stub
    try:
        spec = importlib.util.spec_from_file_location("anolisa_crawl_docs_code", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        for mod_name in injected:
            sys.modules.pop(mod_name, None)


class TestCrawlDocsCodeBlocksAndBrackets(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.crawl_docs = _load_crawl_docs()

    def test_fenced_shell_and_json_brackets_and_spacing_stay_intact(self) -> None:
        doc = (
            "## **示例**\n\n"
            "```bash\n"
            'if [ -f /etc/os-release ] && [ "$rc" -eq 0 ]; then\n'
            "  echo ok\n"
            "fi\n\n\n\n"
            "- keep blank lines before dash\n"
            "```\n\n"
            "~~~json\n"
            '{\n  "removed": [ ]\n}\n'
            "~~~\n"
        )
        expected = (
            "## 示例\n\n"
            "```bash\n"
            'if [ -f /etc/os-release ] && [ "$rc" -eq 0 ]; then\n'
            "  echo ok\n"
            "fi\n\n\n\n"
            "- keep blank lines before dash\n"
            "```\n\n"
            "~~~json\n"
            '{\n  "removed": [ ]\n}\n'
            "~~~\n"
        )
        self.assertEqual(self.crawl_docs.post_process_markdown(doc), expected)

    def test_prose_trims_markdown_links_without_corrupting_plain_brackets(self) -> None:
        raw = (
            "状态标签 [INFO ]、空槽 [ ] 与行内示例 `[keep ](url)` 保持不变，"
            "详见 [快速开始 ](https://help.aliyun.com/zh/alinux/agentic-os)。\n\n\n\n"
            "- 第一项\n\n- 第二项\n"
        )
        expected = (
            "状态标签 [INFO ]、空槽 [ ] 与行内示例 `[keep ](url)` 保持不变，"
            "详见 [快速开始](https://help.aliyun.com/zh/alinux/agentic-os)。\n\n"
            "- 第一项\n- 第二项\n"
        )
        self.assertEqual(self.crawl_docs.post_process_markdown(raw), expected)

    def test_leading_code_span_does_not_open_a_fence(self) -> None:
        span = "```a `` b```"
        block = "```\n# **literal**\n```"
        raw = f"{span}\n\n## **Setup**\n\n{block}\n\n## **Next**"
        expected = f"{span}\n\n## Setup\n\n{block}\n\n## Next"
        self.assertEqual(self.crawl_docs.post_process_markdown(raw), expected)

    def test_tilde_fence_allows_backticks_in_info(self) -> None:
        block = "~~~example `tag`\n# **literal**\n~~~"
        self.assertEqual(self.crawl_docs.post_process_markdown(block), block)


if __name__ == "__main__":
    unittest.main()
