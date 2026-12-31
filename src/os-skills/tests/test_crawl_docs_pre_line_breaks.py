"""Line breaks in cached code blocks must not gain trailing spaces."""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

import test_crawl_docs as support  # noqa: E402


def _page(body: str) -> str:
    return f'<h1>Guide</h1><div class="markdown-body">{body}</div>'


class PreLineBreakInputTests(unittest.TestCase):
    """Check the HTML given to markdownify; needs only the standard library."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.crawl_docs = support._load_crawl_docs()

    def _converter_input(self, body: str):
        with mock.patch.object(
            self.crawl_docs, "_convert_guide", return_value="page text"
        ) as convert:
            self.assertIsNotNone(self.crawl_docs.extract_markdown(_page(body), "/x"))
        return support._simple_soup(convert.call_args.args[0])

    def test_breaks_in_pre_become_plain_newlines(self) -> None:
        for source, expected in (
            ("<code>run \\<br>  --flag</code>", "run \\\n  --flag"),
            ("<code>run \\<br/>\t--flag</code>", "run \\\n\t--flag"),
            ("one<br>two", "one\ntwo"),
            ("<code><span>a<br></span><span>  b</span></code>", "a\n  b"),
            ("<code>a<br><br>b\n\n  c  \nd</code>", "a\n\nb\n\n  c  \nd"),
            ("<code>a\n  b</code>", "a\n  b"),
            ("<code>a\r\n  b\r\n\r\nc</code>", "a\n  b\n\nc"),
            ("<code>a\r  b<br>c</code>", "a\n  b\nc"),
        ):
            with self.subTest(source=source):
                pre = self._converter_input(f"<pre>{source}</pre>").find("pre")
                self.assertEqual(pre.get_text(), expected)
                self.assertEqual(pre.find_all("br"), [])

    def test_only_adjacent_inline_code_fragments_merge(self) -> None:
        body = self._converter_input(
            "<p><code>--</code><code><span>flag</span></code><code>=3</code></p>"
            "<p><code>one</code> <code>two</code></p>"
            "<pre><code>first</code><code>second</code></pre>"
        )
        for block, expected in zip(
            [*body.find_all("p"), *body.find_all("pre")],
            [["--flag=3"], ["one", "two"], ["first", "second"]],
        ):
            self.assertEqual([code.get_text() for code in block.find_all("code")], expected)
        self.assertEqual(body.find("span").get_text(), "flag")

    def test_key_boundaries_do_not_change_literal_examples(self) -> None:
        body = self._converter_input(
            "<p><kbd>Ctrl</kbd><kbd>K</kbd></p>"
            "<p><code>--</code><code>help</code><kbd>Enter</kbd></p>"
            "<p><kbd>Ctrl</kbd>+<kbd>K</kbd></p>"
            "<pre><kbd>one</kbd><kbd>two</kbd></pre>"
        )
        self.assertEqual(
            [p.get_text() for p in body.find_all("p")],
            ["Ctrl K", "--help Enter", "Ctrl+K"],
        )
        self.assertEqual(body.find("pre").get_text(), "onetwo")

    def test_breaks_outside_pre_are_left_to_markdownify(self) -> None:
        body = self._converter_input(
            "<p>note<br>line</p><p><code>x<br>y</code></p>"
            "<table><tr><td>a<br>b</td></tr></table><pre>c<br>d</pre>"
        )
        for name, count in (("p", 1), ("td", 1), ("pre", 0)):
            for tag in body.find_all(name):
                with self.subTest(tag=str(tag)):
                    self.assertEqual(len(tag.find_all("br")), count)


class PreLineBreakMarkdownTests(unittest.TestCase):
    """Check the saved Markdown with the real converter when it is installed."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.crawl_docs = support._load_crawl_docs()
        if not hasattr(cls.crawl_docs.markdownify, "MarkdownConverter"):
            raise unittest.SkipTest("requires markdownify and beautifulsoup4")

    def _saved(self, body: str) -> str:
        page = self.crawl_docs.extract_markdown(_page(body), "/x")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "page.md"
            self.crawl_docs.save_markdown_file(page, path)
            return path.read_text(encoding="utf-8")

    def test_cached_commands_keep_literal_spacing_in_all_inline_code_tags(self) -> None:
        command = 'printf "a  b\tc"'
        for tag in ("code", "kbd", "samp"):
            label = f"Run   <{tag}>{command}</{tag}>"
            for body in (
                f"<p>{label}</p>",
                f"<h2>{label}</h2>",
                f"<table><tr><th>Example</th></tr><tr><td>{label}</td></tr></table>",
            ):
                with self.subTest(tag=tag, body=body):
                    self.assertIn(f"Run `{command}`", self._saved(body))

    def test_adjacent_command_fragments_share_one_delimiter_pair(self):
        saved = self._saved(
            "<p>Set <code>--mode=</code><code>fast</code> now.</p>"
            "<p>Use <code>--</code><code>count</code><code>=3</code>.</p>"
            "<p>Keep <code>foo</code> <code>bar</code> separate.</p>"
            "<pre><code>first</code><code>second</code></pre>"
        )
        self.assertIn("Set `--mode=fast` now.", saved)
        self.assertIn("Use `--count=3`.", saved)
        self.assertIn("Keep `foo` `bar` separate.", saved)
        self.assertIn("firstsecond", saved)

    def test_invisible_editor_spans_keep_keys_and_command_boundaries(self) -> None:
        saved = self._saved(
            "<p>Press <kbd>Ctrl</kbd><span></span><kbd>V</kbd>.</p>"
            "<p><kbd>Alt</kbd><span><!-- keys --><kbd>Shift</kbd><kbd>P</kbd></span></p>"
            "<p>Run <code>sys</code><span><wbr><span><code>tem</code></span></span>"
            "<span><!-- break --></span><code>ctl</code>.</p>"
            "<p><code>one</code><span> </span><code>two</code></p>"
            "<p><code>left</code><span> or </span><code>right</code></p>"
        )
        self.assertIn("Press `Ctrl` `V`.", saved)
        self.assertIn("`Alt` `Shift` `P`", saved)
        self.assertIn("Run `systemctl`.", saved)
        self.assertIn("`one` `two`", saved)
        self.assertIn("`left` or `right`", saved)

    def test_comments_do_not_insert_backticks_in_cached_commands(self) -> None:
        saved = self._saved(
            "<p>Run <code>python -m pip --</code><!-- --><code>version</code>.</p>"
            '<p><a href="/flags"><code>--</code><!-- split --><code>help</code></a></p>'
            "<table><tr><th>Flag</th></tr><tr><td>"
            "<code>--output=</code><!-- a --><!-- b --><code>json</code></td></tr></table>"
            "<p>Press <kbd>Ctrl</kbd><!-- key --><kbd>K</kbd>.</p>"
            "<p><samp>Ready?</samp><!-- prompt --><kbd>Y</kbd></p>"
            "<p>Keep <code>one</code><!-- gap --> <code>two</code> separate.</p>"
        )
        self.assertIn("Run `python -m pip --version`.", saved)
        self.assertIn("[`--help`](", saved)
        self.assertIn("`--output=json`", saved)
        self.assertIn("Press `Ctrl` `K`.", saved)
        self.assertIn("`Ready?` `Y`", saved)
        self.assertIn("Keep `one` `two` separate.", saved)

    def test_only_comments_are_skipped_between_inline_fragments(self) -> None:
        soup = self.crawl_docs.BeautifulSoup(
            "<p><code>a</code><!-- keep --><code>b</code><span>+</span>"
            "<code>c</code><![CDATA[x]]><code>d</code><?pi?><code>e</code></p>"
            "<pre><code>f</code><!-- keep --><code>g</code></pre>",
            "html.parser",
        )
        self.crawl_docs._normalize_inline_code(soup)
        self.assertEqual(
            [tag.get_text() for tag in soup.find_all("code")],
            ["ab", "c", "d", "e", "f", "g"],
        )
        self.assertEqual(str(soup).count("<!-- keep -->"), 2)

    def test_word_breaks_do_not_add_backticks_to_commands_or_keys(self) -> None:
        saved = self._saved(
            "<p>Run <code>system</code><wbr><code>ctl</code> now.</p>"
            "<p>Use <code>--</code><wbr/><code>dry</code><wbr><code>-run</code>.</p>"
            "<p>Press <kbd>Ctrl</kbd><wbr><kbd>K</kbd>.</p>"
            "<p><samp>Ready?</samp><!-- note --><wbr><kbd>Y</kbd></p>"
            "<p>Keep <code>one</code><wbr> <code>two</code> separate.</p>"
            "<p><code>start</code><br><code>end</code></p>"
        )
        self.assertIn("Run `systemctl` now.", saved)
        self.assertIn("Use `--dry-run`.", saved)
        self.assertIn("Press `Ctrl` `K`.", saved)
        self.assertIn("`Ready?` `Y`", saved)
        self.assertIn("Keep `one` `two` separate.", saved)
        self.assertIn("`start`  \n`end`", saved)

    def test_cached_keys_render_as_separate_spans(self) -> None:
        saved = self._saved(
            "<p>Press <kbd>Ctrl</kbd><kbd>Shift</kbd><kbd>P</kbd>.</p>"
            "<p>Run <code>pwd</code><kbd>Enter</kbd>.</p>"
            "<p><samp>Ready?</samp><kbd>Y</kbd></p>"
            "<p><kbd><kbd>Ctrl</kbd>+<kbd>K</kbd></kbd></p>"
            "<p><span><kbd>Ctrl</kbd></span><kbd>C</kbd></p>"
            "<p><kbd>Ctrl</kbd><span><kbd>V</kbd></span></p>"
            "<p>Run <span><code>ls</code></span><code>-l</code>.</p>"
        )
        self.assertIn("Press `Ctrl` `Shift` `P`.", saved)
        self.assertIn("Run `pwd` `Enter`.", saved)
        self.assertIn("`Ready?` `Y`", saved)
        self.assertIn("`Ctrl+K`", saved)
        self.assertIn("`Ctrl` `C`", saved)
        self.assertIn("`Ctrl` `V`", saved)
        self.assertIn("Run `ls-l`.", saved)

    def test_inline_command_preserves_spaces_in_quoted_arguments(self):
        saved = self._saved('<p>Run <code>printf "a  b"</code> now.</p>')
        self.assertIn('printf "a  b"', saved)

    def test_heading_keeps_command_spacing_while_normalizing_prose(self) -> None:
        saved = self._saved(
            '<h2><strong>Run</strong>  <code>printf "a  b"</code><br>now</h2>'
            '<h4>Then\n<code>echo "a\tb"</code></h4>'
        )
        self.assertIn('## Run `printf "a  b"` now', saved.splitlines())
        self.assertIn('#### Then `echo "a\tb"`', saved.splitlines())

    def test_heading_in_a_table_cell_stays_inline(self) -> None:
        saved = self._saved(
            "<table><tr><th>Command</th></tr>"
            '<tr><td><h3>Run <code>printf "a  b"</code></h3></td></tr></table>'
        )
        self.assertIn('| Run `printf "a  b"` |', saved.splitlines())

    def test_break_keeps_children_attached_by_older_parsers(self) -> None:
        from bs4 import BeautifulSoup

        # Recreate the tree produced by Beautiful Soup 4.12 and 4.13
        # for a self-closing break after a bare one.
        soup = BeautifulSoup("<pre><code>prepare<br></code></pre>", "html.parser")
        step = soup.new_tag("span")
        step.string = "verify"
        soup.find("br").append(step)
        self.crawl_docs._use_newlines_in_code_blocks(soup)
        self.assertEqual(soup.find("code").get_text(), "prepare\nverify")

    def test_saved_example_keeps_commands_after_mixed_breaks(self) -> None:
        saved = self._saved(
            "<p>Run these steps:<br>Use a local copy.</p>"
            "<pre><code>prepare<br/>configure<br /><span>verify</span></code></pre>"
        )
        self.assertIn("prepare\nconfigure\nverify", saved)

    def test_fenced_example_keeps_final_argument_space(self) -> None:
        # Losing the escaped space changes the final argument to printf.
        command = "printf '%s' tail\\ "
        for suffix in ("", "\n", "\n\n"):
            with self.subTest(suffix=suffix):
                saved = self._saved(
                    f'<pre><code class="language-sh">{command}{suffix}</code></pre>'
                )
                end = suffix or "\n"
                self.assertIn(f"```sh\n{command}{end}```", saved)

    def test_plain_pre_keeps_padding_and_blank_lines(self) -> None:
        saved = self._saved("<pre><code>\nheader\nvalue   \n\n</code></pre>")
        self.assertIn("```\n\nheader\nvalue   \n\n```", saved)

    def test_cached_command_has_one_break_per_source_newline(self) -> None:
        for newline in ("\r\n", "\r", "\n"):
            with self.subTest(newline=newline):
                content = self._saved(
                    f"<pre><code>run \\{newline}  --flag{newline}</code></pre>"
                )
                self.assertEqual(content.split("```")[1], "\nrun \\\n  --flag\n")

    def test_paragraph_prompts_stay_visible_after_conversion(self) -> None:
        for html, expected in (
            ("<p># systemctl status</p>", r"\# systemctl status"),
            ("<p>&gt;&gt;&gt; 1 + 1</p>", r"\>>> 1 + 1"),
            ("<p>First<br># next</p>", r"\# next"),
            ("<p><span>&gt;</span> run <code>help</code></p>", r"\> run `help`"),
        ):
            with self.subTest(html=html):
                self.assertIn(expected, self._saved(html))

    def test_literal_diff_signs_and_step_numbers_stay_in_paragraphs(self) -> None:
        try:
            from markdown_it import MarkdownIt
        except ImportError:
            self.skipTest("requires markdown-it-py")
        content = self._saved(
            "<p>- old value<br>+ new value</p><p>1) Check</p><p>12. Restart</p>"
        )
        rendered = MarkdownIt().render(content)
        self.assertNotIn("<ul>", rendered)
        self.assertNotIn("<ol", rendered)
        for text in ("- old value", "+ new value", "1) Check", "12. Restart"):
            self.assertIn(text, rendered)

    def test_literal_reference_definitions_remain_visible_paragraphs(self) -> None:
        plain = self._saved("<p>Select [arch] now.</p><p>[arch]: x86_64</p>")
        self.assertIn(r"\[arch]: x86\_64", plain)
        marked = self._saved(
            '<p><span>[mode]</span>: auto</p><p><a href="/docs">docs</a>: read</p>'
            "<p><code>[mode]: manual</code></p><p>[optional] flag</p>"
        )
        self.assertIn(r"\[mode]: auto", marked)
        self.assertIn("[docs](", marked)
        self.assertIn("`[mode]: manual`", marked)
        self.assertIn("[optional] flag", marked)

    def test_reference_escape_keeps_real_links_and_literal_definitions(self) -> None:
        try:
            from markdown_it import MarkdownIt
        except ImportError:
            self.skipTest("requires markdown-it-py")
        from bs4 import BeautifulSoup

        markdown = MarkdownIt("commonmark")
        for prefix, label, text in (
            ("<p>", "a]: b", "a]: b"),
            ("<p><br>", "a]: b", "a]: b"),
            ("<p>Run<br>", r"a\]: b", r"a\]: b"),
            ("<p></p><p>", "a]: b", "a]: b"),
            ("<p>", "<code>a]: b</code>", "a]: b"),
            ("<p>", "see <code>a]: b</code>", "see a]: b"),
        ):
            with self.subTest(prefix=prefix, label=label):
                saved = self._saved(f'{prefix}<a href="/x">{label}</a></p>')
                view = BeautifulSoup(markdown.render(saved), "html.parser")
                self.assertEqual(len(view.find_all("a")), 1)
                self.assertEqual(view.a["href"], "https://help.aliyun.com/x")
                self.assertEqual(view.a.get_text(), text)
                if "<code>" in label:
                    self.assertEqual(view.a.code.get_text(), "a]: b")

        saved = self._saved(r"<p>Run in [test] mode.</p><p>[test]: optional</p><p>[end\]: value</p>")
        view = BeautifulSoup(markdown.render(saved), "html.parser")
        self.assertIsNone(view.find("a"))
        self.assertEqual(
            [p.get_text() for p in view.find_all("p")][-3:],
            ["Run in [test] mode.", "[test]: optional", r"[end\]: value"],
        )

    def test_real_lists_and_non_markers_keep_their_markdown(self) -> None:
        content = self._saved(
            "<ul><li>Install</li></ul><ol><li>Run</li></ol>"
            "<p>-v</p><p>+1</p><p>1.2</p><pre>- old\n+ new</pre>"
        )
        for text in ("- Install", "1. Run", "-v", "+1", "1.2", "- old\n+ new"):
            self.assertIn(text, content)

    def test_real_guide_blocks_and_non_prompts_remain_markup(self) -> None:
        content = self._saved(
            "<h2>Usage</h2><blockquote><p>Note</p></blockquote>"
            "<p>#123</p><p><code>&gt; run</code></p><p>n &gt; 0</p>"
        )
        for expected in ("## Usage", "> Note", "#123", "`> run`", "n > 0"):
            self.assertIn(expected, content)

    def test_task_control_wrappers_keep_the_following_caption(self) -> None:
        text = self._saved(
            '<ul><li><label><input type="checkbox" checked></label> Install</li>'
            '<li><span><input type="checkbox"></span><!--hint--> Restart</li>'
            '<li><p><label><span><input type="checkbox" checked></span></label>'
            "<br><strong>Verify</strong></p></li></ul>"
        )
        for step in ("[x] Install", "[ ] Restart", "[x] **Verify**"):
            self.assertIn("- " + step, text.splitlines())

    def test_task_control_wrappers_stop_at_blocks_and_other_controls(self) -> None:
        text = self._saved(
            '<ul><li><p><span><input type="checkbox"></span></p><p>Next</p></li>'
            '<li><label><input type="checkbox" checked></label>'
            "<ul><li>Nested</li></ul></li>"
            '<li><span><input type="checkbox"></span>A<input type="checkbox">B</li>'
            '<li>Prefix <span><input type="checkbox"></span>Tail</li></ul>'
        )
        self.assertNotIn("[x]", text)
        self.assertNotIn("[ ]", text)
        for label in ("Next", "Nested", "Prefix", "Tail"):
            self.assertIn(label, text)

    def test_wrapped_checkboxes_identify_visible_inline_captions(self) -> None:
        text = self._saved(
            '<ul><li><span><input type="checkbox" checked></span>'
            "<kbd>Enter</kbd> to confirm</li>"
            '<li><label><input type="checkbox"></label>'
            "<span></span><br><samp>Ready</samp></li>"
            '<li><span><input type="checkbox" checked></span><span></span></li></ul>'
        )
        self.assertIn("- [x] `Enter` to confirm", text.splitlines())
        self.assertIn("- [ ] `Ready`", text.splitlines())
        self.assertEqual(text.count("[x]"), 1)

    def test_task_list_retains_checked_and_pending_steps(self) -> None:
        text = self._saved(
            '<ul><li><input type="checkbox" checked disabled> Install</li>'
            '<li><input type="checkbox" disabled> Restart</li></ul>'
        )
        self.assertIn("- [x] Install", text)
        self.assertIn("- [ ] Restart", text)

    def test_task_comments_do_not_become_labels_or_hide_state(self) -> None:
        text = self._saved(
            '<ul><li><!--step--><input type="checkbox" checked> Install</li>'
            '<li><label><input type="checkbox"><!--draft--> Restart</label></li>'
            '<li><p><input type="checkbox" checked><!--note--></p><p>Later</p></li></ul>'
        )
        self.assertIn("- [x] Install", text.splitlines())
        self.assertIn("- [ ] Restart", text.splitlines())
        self.assertIn("Later", text)
        self.assertEqual(text.count("[x]"), 1)
        for comment in ("step", "draft", "note"):
            self.assertNotIn(comment, text)

    def test_multiline_task_labels_stay_with_their_markers(self) -> None:
        text = self._saved(
            '<ul><li><p><input type="checkbox" checked>\n  Install</p></li>'
            '<li><label><input type="checkbox"> \n  Restart</label></li>'
            '<li><input type="checkbox" checked>\n  Finish</li></ul>'
        )
        self.assertIn("- [x] Install", text)
        self.assertIn("- [ ] Restart", text)
        self.assertIn("- [x] Finish", text)

    def test_nested_task_list_retains_parent_and_child_markers(self) -> None:
        text = self._saved(
            '<ul><li><input type="checkbox" checked> Parent'
            '<ul><li><input type="checkbox"> Child</li></ul></li></ul>'
        )
        self.assertIn("- [x] Parent", text.splitlines())
        child = next(line for line in text.splitlines() if "[ ] Child" in line)
        self.assertRegex(child, r"^\s+- \[ \] Child$")

    def test_leading_task_label_break_does_not_split_marker(self) -> None:
        text = self._saved(
            '<ul><li><p><input type="checkbox" checked><br> Restore</p></li>'
            '<li><p><input type="checkbox"></p><p>Details only</p></li></ul>'
        )
        self.assertIn("- [x] Restore", text.splitlines())
        self.assertNotIn("[ ]", text)
        self.assertIn("Details only", text)

    def test_saved_shell_continuation_still_runs(self) -> None:
        shell = shutil.which("sh")
        for line_break in ("<br>", "<br/>", "\n"):
            with self.subTest(line_break=line_break):
                content = self._saved(
                    f"<pre><code>printf '%s' \\{line_break}  'guide-ok'</code></pre>"
                )
                code = content.split("```")[1]
                self.assertEqual(code, "\nprintf '%s' \\\n  'guide-ok'\n")
                if shell is None:
                    self.skipTest("executing the saved command requires sh")
                result = subprocess.run(
                    [shell, "-c", code], capture_output=True, text=True, timeout=10
                )
                self.assertEqual((result.returncode, result.stdout), (0, "guide-ok"))

    def test_quantity_exponents_and_indices_survive_caching(self) -> None:
        text = self._saved("<p>2<sup>10</sup> bytes, x<sub>i</sub></p>")
        self.assertIn("2<sup>10</sup> bytes", text)
        self.assertIn("x<sub>i</sub>", text)

    def test_explicit_cell_breaks_survive_without_a_pre_or_image(self) -> None:
        content = self._saved(
            "<table><tr><th>Action<br>Command</th><th>Unit</th></tr>"
            "<tr><td><code>stop</code><br/><code>start</code></td>"
            "<td>demo</td></tr></table>"
        )
        rows = [line for line in content.splitlines() if line.startswith("|")]
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0], "| Action<br>Command | Unit |")
        self.assertEqual(rows[2], "| `stop`<br>`start` | demo |")

    def test_multiline_pre_in_table_cell_keeps_a_visible_line_boundary(self):
        try:
            from markdown_it import MarkdownIt
        except ImportError:
            self.skipTest("requires markdown-it-py")
        content = self._saved(
            "<table><tr><th>test</th><th>use</th></tr>"
            "<tr><td>cmd</td><td><pre>echo 1\necho 2</pre></td></tr></table>"
        )
        rows = [line for line in content.splitlines() if line.startswith("|")]
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[2], "| cmd | ``` echo 1 ```<br>``` echo 2 ``` |")
        rendered = MarkdownIt("commonmark").enable("table").render(content)
        self.assertIn("<td><code>echo 1</code><br><code>echo 2</code></td>", rendered)
        self.assertNotIn("<code>echo 1 echo 2</code>", rendered)

    def test_table_pre_keeps_command_padding(self) -> None:
        command = "printf '%s' tail\\ "
        for suffix in ("", "\n", "<br>"):
            with self.subTest(suffix=suffix):
                content = self._saved(
                    "<table><tr><th>Command</th><th>Result</th></tr>"
                    f'<tr><td><pre><code class="language-sh">{command}{suffix}</code></pre></td>'
                    "<td>ok</td></tr></table>"
                )
                self.assertIn(f"| ``` {command} ``` | ok |", content.splitlines())

    def test_rendered_table_code_preserves_each_line(self) -> None:
        try:
            from markdown_it import MarkdownIt
        except ImportError:
            self.skipTest("requires markdown-it-py")
        markdown = MarkdownIt("commonmark").enable("table")
        content = self._saved(
            "<table><tr><th><pre>  input  </pre></th><th>Result</th></tr>"
            "<tr><td><pre>printf '%s' tail\\ <br>  next\t\n\n"
            "  \n``` a|b  </pre></td><td>ok</td></tr></table>"
        )
        rendered = markdown.render(content)
        self.assertIn("<th><code>  input  </code></th>", rendered)
        self.assertIn(
            "<td><code>printf '%s' tail\\ </code><br><code>  next\t</code><br><br>"
            "<code>  </code><br><code>``` a|b  </code></td>",
            rendered,
        )
        self.assertEqual(rendered.count("<td>"), 2)
        self.assertIn("<td>ok</td>", rendered)

    def test_table_pre_does_not_merge_neighboring_commands(self) -> None:
        try:
            from markdown_it import MarkdownIt
        except ImportError:
            self.skipTest("requires markdown-it-py")
        markdown = MarkdownIt("commonmark").enable("table")
        for block, lines in (("one\ntwo ", ["one", "two "]), ("\n", []), ("", [])):
            with self.subTest(block=block):
                saved = self._saved(
                    "<table><tr><th>Steps</th></tr><tr><td>"
                    f"<code>before</code><pre>{block}</pre><code>after</code>"
                    "</td></tr></table>"
                )
                commands = [
                    child.content
                    for token in markdown.parse(saved)
                    for child in token.children or []
                    if child.type == "code_inline"
                ]
                self.assertEqual(commands, ["before", *lines, "after"])

    def test_inline_code_keeps_edge_spaces(self) -> None:
        try:
            from markdown_it import MarkdownIt
        except ImportError:
            self.skipTest("requires markdown-it-py")
        markdown = MarkdownIt("commonmark").enable("table")
        command = "printf '%s' tail\\ "
        saved = self._saved(
            f"<p>Run <code>{command}</code> or <code> --flag </code>.</p>"
            "<table><tr><th>Command</th><th>Result</th></tr>"
            f"<tr><td><code>{command}</code></td><td>ok</td></tr>"
            "<tr><td><kbd>Ctrl </kbd><samp> done</samp></td>"
            "<td>ok</td></tr></table>"
        )
        commands = [
            child.content
            for token in markdown.parse(saved)
            for child in token.children or []
            if child.type == "code_inline"
        ]
        self.assertEqual(
            commands, [command, " --flag ", command, "Ctrl ", " done"]
        )
        keys = self._saved("<p>Press <kbd>Ctrl </kbd> then <samp> done</samp>.</p>")
        self.assertIn("` Ctrl  `", keys)
        self.assertIn("`  done `", keys)

    def test_prose_tables_and_long_fences_keep_their_layout(self) -> None:
        content = self._saved(
            "<p>note<br>line</p>"
            "<table><tr><th>h</th><th>i</th></tr>"
            "<tr><td>a<br>b</td><td><pre>c<br>d</pre></td></tr></table>"
            "<pre><code>```<br>    x<br>```</code></pre>"
        )
        self.assertIn("note  \nline", content)
        self.assertIn("| a<br>b | ``` c ```<br>``` d ``` |", content)
        self.assertIn("````\n```\n    x\n```\n````", content)


if __name__ == "__main__":
    unittest.main()
