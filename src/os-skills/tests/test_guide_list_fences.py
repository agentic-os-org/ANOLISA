"""Offline regressions for guide code fences on list continuation lines."""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "others" / "anolisa-guide" / "scripts" / "crawl_docs.py"
spec = importlib.util.spec_from_file_location("guide_crawler", SCRIPT)
assert spec is not None and spec.loader is not None
crawler = importlib.util.module_from_spec(spec)
spec.loader.exec_module(crawler)


class ListFenceTests(unittest.TestCase):
    def assert_cleaned(self, source: str, expected: str) -> None:
        result = crawler.post_process_markdown(source)
        self.assertEqual(result, expected)
        self.assertEqual(crawler.post_process_markdown(result), result)

    def test_item_width_controls_continuation_indent(self) -> None:
        for marker in ("9. ", "10. ", "100. ", "10) ", "  +  ", "  10.   "):
            with self.subTest(marker=marker):
                pad = " " * len(marker)
                block = (
                    f"{marker}Setup\n\n{pad}Run this command.\n\n"
                    f"{pad}```sh\n{pad}echo '[keep ](url)'\n\n\n\n"
                    f"{pad}echo ok\n{pad}```"
                )
                self.assert_cleaned(
                    block + "\n\n11. [trim ](dst)\n\n## **Next**  step",
                    block + "\n\n11. [trim](dst)\n\n## Next step",
                )

    def test_nested_containers_and_quoted_blank_lines(self) -> None:
        cases = (
            ("- Outer\n  * Inner\n\n", "    "),
            ("- 10. Inner\n\n", "      "),
            ("> 10. Setup\n>\n", ">     "),
            ("10. Setup\n\n", "    > "),
            ("10. Setup\n    > - Inner\n    >\n", "    >   "),
        )
        for intro, prefix in cases:
            with self.subTest(intro=intro):
                block = (
                    f"{intro}{prefix}~~~sh\n{prefix}[keep ](url)\n"
                    f"{prefix}~~~~\n\n"
                )
                self.assert_cleaned(block + "[trim ](dst)", block + "[trim](dst)")

    def test_same_line_fence_then_another_block_in_the_item(self) -> None:
        first = "10. ```sh\n    echo first\n    ```\n\n"
        second = "    ~~~\n    [keep ](url)\n    ~~~"
        self.assert_cleaned(
            first + "    [trim ](dst)\n\n" + second,
            first + "    [trim](dst)\n\n" + second,
        )

    def test_child_dedent_keeps_only_parent_column(self) -> None:
        block = (
            "10. Parent\n    - Child\n\n    More text\n\n"
            "       ~~~\n    [keep ](url)\n    ~~~\n\n"
            "        ~~~\n\n"
        )
        self.assert_cleaned(block + "[trim ](dst)", block + "[trim](dst)")

    def test_only_matching_container_and_marker_close_the_fence(self) -> None:
        block = (
            "> 10. Setup\n>\n>     ````md\n"
            ">     ```\n>     ~~~~\n>     ```` text\n"
            ">         ````\n>     [keep ](url)\n>\n"
            ">        `````\n\n"
        )
        self.assert_cleaned(block + "[trim ](dst)", block + "[trim](dst)")

    def test_indent_limit_is_relative_to_the_current_item(self) -> None:
        for intro, indent in (
            ("", "    "),
            ("", "\t"),
            ("10. Item\n\n", "        "),
            ("10. Item\n\nBody\n\n", "    "),
            ("A paragraph\n10. Still prose\n\n", "    "),
            ("10. Item\n- Sibling\n\n", "      "),
            ("> 10. Quoted\n\n", "    "),
            ("> 10. Quoted\n\n> ", "    "),
            ("    10. Literal\n\n", "    "),
            ("- - -\n\n", "    "),
            ("1234567890. Literal\n\n", "            "),
        ):
            with self.subTest(intro=intro, indent=indent):
                literal = f"{intro}{indent}~~~sh\n\n"
                self.assert_cleaned(
                    literal + "## **Title**\n[trim ](dst)",
                    literal + "## Title\n[trim](dst)",
                )

    def test_ordered_sibling_after_wrapped_item_starts_a_new_column(self) -> None:
        block = (
            "## Steps\n9. First\n   wrapped text\n10. Next\n\n"
            "    ~~~sh\n    [keep ](url)\n    ~~~\n\n"
        )
        self.assert_cleaned(block + "[trim ](dst)", block + "[trim](dst)")

    def test_code_cannot_seed_list_state_or_close_at_four_spaces(self) -> None:
        block = (
            "```md\n10. Literal\n    ```\n\n[keep ](url)\n```\n\n"
            "    ~~~sh\n\n"
        )
        self.assert_cleaned(block + "[trim ](dst)", block + "[trim](dst)")

    def test_backtick_in_info_keeps_continuation_as_prose(self) -> None:
        intro = "10. Item\n\n    ```a ` b```\n\n"
        self.assert_cleaned(intro + "[trim ](dst)", intro + "[trim](dst)")

    def test_html_examples_keep_the_complete_rendered_command(self) -> None:
        try:
            from markdown_it import MarkdownIt

            crawler._load_crawl_dependencies()
        except ImportError as error:
            self.skipTest(str(error))

        parser = MarkdownIt()
        command = 'echo "[keep ](url)"\n\n\n\necho ok'
        cases = (
            ('<ol start="9"><li>', "</li></ol>"),
            ('<ol start="10"><li>', "</li></ol>"),
            ('<ol start="100"><li>', "</li></ol>"),
            ('<ol><li value="10">', "</li></ol>"),
            ("<ul><li>Outer<ul><li>", "</li></ul></li></ul>"),
        )
        for start, end in cases:
            with self.subTest(start=start):
                page = (
                    f'<div class="markdown-body">{start}Setup'
                    f'<pre><code class="language-sh">{command}</code></pre>'
                    f"{end}<p>See [trim ](dst)</p></div>"
                )
                result = crawler.extract_markdown(page, "/faq")["content"]
                fences = [
                    (token.info, token.content)
                    for token in parser.parse(result)
                    if token.type == "fence"
                ]
                self.assertEqual(fences, [("sh", command + "\n")])
                self.assertTrue(result.endswith("See [trim](dst)"))
                self.assertEqual(crawler.post_process_markdown(result), result)


if __name__ == "__main__":
    unittest.main()
