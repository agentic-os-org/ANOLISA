#!/usr/bin/env python3
"""Regression tests for crawl_docs.py post_process_markdown() heading handling.

Verifies that de-bolding Markdown headings strips `**` markers without deleting
leading bold words and leaves `#` comment lines inside fenced code blocks intact.
"""

import importlib.util
import sys
import types
import unittest
from pathlib import Path

# Avoid writing .pyc files into the tracked skill directory (keeps test_raw_packaging clean).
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
        spec = importlib.util.spec_from_file_location("anolisa_crawl_docs", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        for mod_name in injected:
            sys.modules.pop(mod_name, None)


class TestCrawlDocsPostProcessHeadings(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.crawl_docs = _load_crawl_docs()

    def test_bold_prefix_heading_text_is_preserved(self):
        cases = [
            ("#### **步骤 1**：安装依赖", "#### 步骤 1：安装依赖"),
            ("### **Step 1**: Install", "### Step 1: Install"),
            ("## **重要** 说明", "## 重要 说明"),
            ("## **快速开始** ", "## 快速开始"),
            ("#### **什么** **是** Agent OS", "#### 什么 是 Agent OS"),
            ("#### **标题**", "#### 标题"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(self.crawl_docs.post_process_markdown(raw), expected)

    def test_fenced_code_block_hash_comments_are_not_rewritten(self):
        doc = (
            "## **配置** 示例\n\n"
            "```bash\n"
            "# **keep bold**  and   spaces\n"
            "echo ok\n"
            "```\n\n"
            "### **后续** 步骤\n"
        )
        expected = (
            "## 配置 示例\n\n"
            "```bash\n"
            "# **keep bold**  and   spaces\n"
            "echo ok\n"
            "```\n\n"
            "### 后续 步骤\n"
        )
        self.assertEqual(self.crawl_docs.post_process_markdown(doc), expected)


if __name__ == "__main__":
    unittest.main()
