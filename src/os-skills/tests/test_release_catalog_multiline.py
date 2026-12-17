"""Regression test for multiline TOML strings in release_catalog.py."""
import importlib.util
import pathlib
import tomllib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[3]
SPEC = importlib.util.spec_from_file_location(
    "release_catalog",
    ROOT / "src/os-skills/packaging/release_catalog.py",
)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class ReleaseCatalogMultilineTests(unittest.TestCase):
    def test_ignores_table_headers_inside_multiline_strings_and_comments(self) -> None:
        tq = '"' * 3
        text = (
            '[component]\n'
            'name = "os-skills"\n'
            f'description = {tq}\n'
            '[adapters] is prose, not a table.\n'
            '[[adapters.openclaw.skills]] is also prose.\n'
            f'{tq}\n'
            '# [[adapters]] in a comment\n'
            '[[adapters]]\n'
            'framework = "openclaw"\n'
            '[[adapters.openclaw.skills]]\n'
            'name = "example"\n'
            'source = "{datadir}/skills/example/"\n'
            '[[adapters.openclaw.skills]]\n'
            'name = "removed"\n'
            'source = "{datadir}/skills/removed/"\n'
        )
        tomllib.loads(text)
        result = MODULE.release_manifest(text, [pathlib.Path("ai/example")])
        tomllib.loads(result)
        self.assertIn("[adapters] is prose", result)
        self.assertIn("[[adapters.openclaw.skills]] is also prose.", result)
        self.assertIn('name = "example"', result)
        self.assertNotIn('name = "removed"', result)

    def test_single_line_triple_quote_tokens_and_escaped_quotes(self) -> None:
        tq = '"' * 3
        sq = "'" * 3
        text = (
            '[component]\n'
            'name = "os-skills"\n'
            f'note = "{sq}"\n'
            f"literal_note = '{tq}'\n"
            f'escaped = {tq}\n'
            'prefix \\"\\"\\" [adapters] is still prose\n'
            f'{tq}\n'
            '[[adapters]]\n'
            'framework = "openclaw"\n'
            '[[adapters.openclaw.skills]]\n'
            'name = "example"\n'
            'source = "{datadir}/skills/example/"\n'
            '[[adapters.openclaw.skills]]\n'
            'name = "removed"\n'
            'source = "{datadir}/skills/removed/"\n'
        )
        tomllib.loads(text)
        result = MODULE.release_manifest(text, [pathlib.Path("ai/example")])
        tomllib.loads(result)
        self.assertIn('name = "example"', result)
        self.assertNotIn('name = "removed"', result)


if __name__ == "__main__":
    unittest.main()
