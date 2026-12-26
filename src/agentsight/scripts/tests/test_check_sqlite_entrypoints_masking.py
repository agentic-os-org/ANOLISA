"""Non-code braces must not hide production lines from the SQLite gate.

`production_lines()` tracks the `#[cfg(test)] mod` block by brace depth.
Counting braces inside strings, chars, and comments kept the depth
positive after the test module ended, so a direct `Connection::open`
after it was never scanned; conversely, a call merely named in a
comment or string was reported as a violation.
"""

from __future__ import annotations

import importlib.util
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "check-sqlite-entrypoints.py"
_spec = importlib.util.spec_from_file_location("check_sqlite_entrypoints", SCRIPT)
checker = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(checker)


class MaskingTests(unittest.TestCase):
    def scan(self, source: str):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "src").mkdir()
            (root / "src" / "lib.rs").write_text(source, encoding="utf-8")
            return checker.scan(root)

    def test_non_code_brace_in_test_module_does_not_hide_production(self):
        for line in (
            'let s = "{";',
            'let s = "\\"{";',
            "let c = '{';",
            r"let c = '\u{7b}';",
            'let s = r#"{"#;',
            'let s = r"{";',
            'let s = br#"{"#;',
            'let s = b"{";',
            'let s = c"{";',
            "// {",
            "/// {",
            "/* { */",
            "/* outer /* inner { */ still comment { */",
        ):
            with self.subTest(line=line):
                violations = self.scan(
                    "#[cfg(test)]\n"
                    "mod tests {\n"
                    "    fn fixture() {\n"
                    f"        {line}\n"
                    "    }\n"
                    "}\n"
                    'fn open() { let _ = Connection::open("unsafe.db"); }\n'
                )
                self.assertEqual(
                    violations, [(Path("src/lib.rs"), 7, "direct SQLite open")]
                )

    def test_call_named_in_non_code_is_not_a_violation(self):
        for source in (
            '// never call Connection::open("x.db") directly\n',
            'fn doc() { let s = "Connection::open(\\"x.db\\")"; }\n',
            '/* Connection::open("x.db") */\n',
            'fn doc() { let s = r#"Connection::open("x.db")"#; }\n',
        ):
            with self.subTest(source=source):
                self.assertEqual(self.scan(source), [])

    def test_cfg_test_named_in_non_code_hides_nothing(self):
        violations = self.scan(
            "// #[cfg(test)]\n"
            'fn open() { let _ = Connection::open("unsafe.db"); }\n'
        )
        self.assertEqual(violations, [(Path("src/lib.rs"), 2, "direct SQLite open")])

    def test_lifetimes_are_not_masked_as_char_literals(self):
        violations = self.scan(
            "fn pick<'a, 'b>(x: &'a str, _y: &'b str) -> &'a str { x }\n"
            'fn open() { let _ = Connection::open("unsafe.db"); }\n'
        )
        self.assertEqual(violations, [(Path("src/lib.rs"), 2, "direct SQLite open")])

    def test_multiline_raw_string_brace_does_not_hide_production(self):
        violations = self.scan(
            "#[cfg(test)]\n"
            "mod tests {\n"
            "    fn fixture() {\n"
            '        let s = r#"\n'
            "{\n"
            '"#;\n'
            "    }\n"
            "}\n"
            'fn open() { let _ = Connection::open("unsafe.db"); }\n'
        )
        self.assertEqual(violations, [(Path("src/lib.rs"), 9, "direct SQLite open")])

    def test_comment_between_cfg_test_and_mod_keeps_pending(self):
        # A comment-only line masks to blank; it must not cancel the
        # pending #[cfg(test)] before its `mod` line arrives.
        for comment, production_line in (
            ("/* helpers { */\n", 6),
            ("/* helpers\n   { still comment */\n", 7),
            ("// helpers {\n", 6),
        ):
            with self.subTest(comment=comment):
                violations = self.scan(
                    "#[cfg(test)]\n"
                    f"{comment}"
                    "mod tests {\n"
                    '    fn opens() { let _ = Connection::open("fixture.db"); }\n'
                    "}\n"
                    'fn open() { let _ = Connection::open("unsafe.db"); }\n'
                )
                self.assertEqual(
                    violations,
                    [(Path("src/lib.rs"), production_line, "direct SQLite open")],
                )

    def test_unterminated_non_code_does_not_swallow_rest_of_file(self):
        # Invalid Rust, but the gate must fail closed: no exception, and
        # lines after the unterminated construct are still scanned
        # instead of being masked to EOF and silently passing. The
        # production line carries no quote, or it would close the string.
        for opener in (
            'fn broken() { let s = "unterminated {',
            'fn broken() { let s = r#"unterminated {',
            "/* unterminated {",
        ):
            with self.subTest(opener=opener):
                violations = self.scan(
                    f"{opener}\n"
                    "fn open() { let _ = Connection::open(path); }\n"
                )
                self.assertEqual(
                    violations, [(Path("src/lib.rs"), 2, "direct SQLite open")]
                )

    def test_real_call_after_string_on_same_line_is_flagged(self):
        violations = self.scan(
            'fn open() { let s = "{"; let _ = Connection::open("unsafe.db"); }\n'
        )
        self.assertEqual(violations, [(Path("src/lib.rs"), 1, "direct SQLite open")])


if __name__ == "__main__":
    unittest.main()
