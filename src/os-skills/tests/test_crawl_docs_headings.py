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

    def test_section_hashes_survive_heading_cleanup(self) -> None:
        for raw, expected in (
            ("## Show ##", r"## Show \##"),
            ("### #", r"### \#"),
            ("## **Show ##**", r"## Show \##"),
            ("> ## Option ###", r"> ## Option \###"),
            ("## C#", "## C#"),
            ("  ##", "  ##"),
            ("- ### End ##", r"- ### End \##"),
            ("##  More ###", r"## More \###"),
            ("## Run `echo #`", "## Run `echo #`"),
            ("## [API](https://example.org/#)", "## [API](https://example.org/#)"),
            ("```\n## Show ##\n```", "```\n## Show ##\n```"),
        ):
            with self.subTest(raw=raw):
                clean = self.crawl_docs.post_process_markdown(raw)
                self.assertEqual(clean, expected)
                self.assertEqual(self.crawl_docs.post_process_markdown(clean), clean)

    def test_hash_only_section_renders_as_a_nonempty_heading(self) -> None:
        try:
            from markdown_it import MarkdownIt
        except ImportError:
            self.skipTest("requires markdown-it-py")
        text = self.crawl_docs.post_process_markdown("## Show ##\n\n### #")
        rendered = MarkdownIt().render(text)
        self.assertIn("<h2>Show ##</h2>", rendered)
        self.assertIn("<h3>#</h3>", rendered)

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

    def test_heading_preserves_link_destination_and_title(self) -> None:
        target = '(https://example.org/a(b)?pattern=**/*.py "keep **  here")'
        raw = f"## **Use** [**files**]{target}  `**` **now**"
        self.assertEqual(
            self.crawl_docs.post_process_markdown(raw),
            f"## Use [files]{target} `**` now",
        )

    def test_heading_inline_code_keeps_literal_markers_and_spacing(self) -> None:
        cases = [
            ("## Match `**/*.log`", "## Match `**/*.log`"),
            ('## Run `printf "a  b"`', '## Run `printf "a  b"`'),
            ("## Use `a\tb`", "## Use `a\tb`"),
            (
                "## **Match** `**/*.log`  **then** `a  b`",
                "## Match `**/*.log` then `a  b`",
            ),
            (
                "## **Use** ``echo `**/*.log`  done`` **now**",
                "## Use ``echo `**/*.log`  done`` now",
            ),
            (
                "## **Use** ``a ``` **/*.log`` **now**",
                "## Use ``a ``` **/*.log`` now",
            ),
            (
                "## **Use** `a ``` [label ](url) **/*.log` **now**",
                "## Use `a ``` [label ](url) **/*.log` now",
            ),
            (
                r"## **Show** \`**literal**\` and `**/*.log`",
                r"## Show \`literal\` and `**/*.log`",
            ),
            (r"## **Match** \\`**/*.log`", r"## Match \\`**/*.log`"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(self.crawl_docs.post_process_markdown(raw), expected)

    def test_heading_unmatched_backticks_keep_existing_prose_cleanup(self) -> None:
        cases = [
            ("## **Use** `**literal**  text", "## Use `literal text"),
            ("## **Use** ``**literal**`  text", "## Use ``literal` text"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(self.crawl_docs.post_process_markdown(raw), expected)

    def test_heading_link_cleanup_only_changes_prose(self) -> None:
        cases = [
            (
                '## **Read** [guide ](url) and `a ``` [label ](url)`',
                '## Read [guide](url) and `a ``` [label ](url)`',
            ),
            ('## **Read** [`**/*.log` ](url)', '## Read [`**/*.log`](url)'),
            ('Read [`literal` ](url)', 'Read [`literal`](url)'),
            ('## [guide `x ](fake)`](real)', '## [guide `x ](fake)`](real)'),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(self.crawl_docs.post_process_markdown(raw), expected)

    def test_link_targets_do_not_take_backticks_from_heading_code(self) -> None:
        targets = [
            'https://example.com/path`part',
            'https://example.com/a(b)`part',
            '<https://example.com/a)`part>',
            'url "title `part"',
            "url 'title )`part'",
        ]
        for target in targets:
            with self.subTest(target=target):
                raw = f'## **Read** [guide]({target}) `**/*.log`'
                expected = f'## Read [guide]({target}) `**/*.log`'
                self.assertEqual(self.crawl_docs.post_process_markdown(raw), expected)

    def test_prose_link_cleanup_can_still_cross_line_endings(self) -> None:
        raw = '[guide \n](url)\n\n## **Run** `**/*.log`'
        expected = '[guide](url)\n\n## Run `**/*.log`'
        self.assertEqual(self.crawl_docs.post_process_markdown(raw), expected)

    def test_heading_preserves_escaped_brackets_and_odd_backslash_labels(self) -> None:
        cases = [
            (
                r'## **Read** [foo\ ](https://example.com/guide) and \[bar ](https://example.com/lit)',
                r'## Read [foo\ ](https://example.com/guide) and \[bar ](https://example.com/lit)',
            ),
            (
                r'## **Read** [foo\\ ](https://example.com/guide) and \\[bar ](https://example.com/lit)',
                r'## Read [foo\\](https://example.com/guide) and \\[bar](https://example.com/lit)',
            ),
            (
                r'### **Check** \\[foo\ ](https://example.com/odd) and \[bar\\ ](https://example.com/esc)',
                r'### Check \\[foo\ ](https://example.com/odd) and \[bar\\ ](https://example.com/esc)',
            ),
            (
                r'## **Match** \[bar ](https://example.com/x) `**/*.log` [ok ](https://example.com/ok)',
                r'## Match \[bar ](https://example.com/x) `**/*.log` [ok](https://example.com/ok)',
            ),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(self.crawl_docs.post_process_markdown(raw), expected)

    def test_heading_boundaries_stop_unmatched_backticks_while_prose_spans_wrap(self) -> None:
        cases = [
            (
                "## **Use** `unmatched\nSee [guide ](https://example.com/after-heading) and `ok`",
                "## Use `unmatched\nSee [guide](https://example.com/after-heading) and `ok`",
            ),
            (
                "Intro `unmatched\n## **Next** [guide ](https://example.com/in-heading) and `ok`",
                "Intro `unmatched\n## Next [guide](https://example.com/in-heading) and `ok`",
            ),
            (
                "## **Guide**\nRun `cmd\n[keep ](https://example.com/code)` and [clean ](https://example.com/prose)",
                "## Guide\nRun `cmd\n[keep ](https://example.com/code)` and [clean](https://example.com/prose)",
            ),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(self.crawl_docs.post_process_markdown(raw), expected)


if __name__ == "__main__":
    unittest.main()
