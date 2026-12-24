"""Regression tests for indented fence detection in crawl_docs.post_process_markdown.

CommonMark (§4.5) allows at most three leading spaces before a fenced code block
delimiter. Four or more leading spaces (or a leading tab) form an indented code
block, not a fence. Previously `line.lstrip()` stripped arbitrary indentation,
causing indented literal backticks/tildes to open or close a fence and corrupt
heading normalization and prose cleanup for the rest of the document.
"""

from __future__ import annotations

import importlib.util
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "others"
    / "anolisa-guide"
    / "scripts"
    / "crawl_docs.py"
)


def _stub_modules() -> dict[str, types.ModuleType]:
    stubs: dict[str, types.ModuleType] = {}
    for mod_name in ("requests", "bs4", "markdownify"):
        if mod_name in sys.modules:
            continue
        try:
            __import__(mod_name)
            continue
        except ImportError:
            pass
        mod = types.ModuleType(mod_name)
        if mod_name == "bs4":
            mod.BeautifulSoup = lambda *_a, **_kw: None
        elif mod_name == "markdownify":
            mod.markdownify = lambda text, **_kw: text
        stubs[mod_name] = mod
    return stubs


def _load_crawl_docs():
    with mock.patch.dict(sys.modules, _stub_modules()):
        spec = importlib.util.spec_from_file_location(
            "anolisa_crawl_docs_indented_fence_under_test", SCRIPT
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        assert spec.loader is not None
        spec.loader.exec_module(module)
        return module


class TestPostProcessIndentedFences(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.crawl_docs = _load_crawl_docs()

    def test_four_space_indented_backticks_do_not_open_fence(self) -> None:
        source = "\n".join(
            [
                "    ```python",
                "    x = 1",
                "",
                "## **Heading**   Title",
                "",
                "[Link  ](https://example.com)",
            ]
        )
        result = self.crawl_docs.post_process_markdown(source)
        self.assertIn("## Heading Title", result)
        self.assertIn("[Link](https://example.com)", result)

    def test_tab_indented_backticks_do_not_open_fence(self) -> None:
        source = "\n".join(
            [
                "\t~~~sh",
                "\techo hi",
                "",
                "## **Tab**  Heading",
            ]
        )
        result = self.crawl_docs.post_process_markdown(source)
        self.assertIn("## Tab Heading", result)

    def test_four_space_indented_closer_does_not_close_real_fence(self) -> None:
        source = "\n".join(
            [
                "```markdown",
                "    ```",
                "## **Keep**  Inside",
                "```",
                "",
                "## **Clean**  Outside",
            ]
        )
        result = self.crawl_docs.post_process_markdown(source)
        self.assertIn("## **Keep**  Inside", result)
        self.assertIn("## Clean Outside", result)

    def test_three_space_indented_fence_still_works(self) -> None:
        source = "\n".join(
            [
                "   ```python",
                "## **Keep**  Inside",
                "   ```",
                "",
                "## **Clean**  Outside",
            ]
        )
        result = self.crawl_docs.post_process_markdown(source)
        self.assertIn("## **Keep**  Inside", result)
        self.assertIn("## Clean Outside", result)


if __name__ == "__main__":
    unittest.main()
