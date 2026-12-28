"""Exercise manifest parsing and validation in the os-skills packaging tools."""

from __future__ import annotations

import sys
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
PACKAGING = ROOT / "packaging"
with patch.object(sys, "path", [str(PACKAGING), *sys.path]):
    from release_catalog import release_manifest

ADAPTER = (
    "[[adapters]]\n"
    'framework = "openclaw"\n'
    'name = "os-skills-openclaw"\n'
    'display_name = "OS Skills for OpenClaw"\n'
    'adapter_type = "skill_bundle"\n'
    'trust = "first-party"\n'
    'dest = "{datadir}/skills"\n'
    'detect = { binary = "openclaw" }\n'
)


def skill_entry(name: str, quote: str = '"') -> str:
    return (
        "[[adapters.openclaw.skills]]\n"
        f"name = {quote}{name}{quote}\n"
        f"source = {quote}{{datadir}}/skills/{name}/{quote}\n"
    )


class ReleaseManifestParsingTest(unittest.TestCase):
    def test_table_headers_inside_multiline_strings_are_preserved(self) -> None:
        for delimiter in ('"""', "'''"):
            with self.subTest(delimiter=delimiter):
                text = (
                    "manifest_version = 2\n"
                    "[component]\n"
                    'name = "os-skills"\n'
                    f"description = {delimiter}\n"
                    "[adapters]\n"
                    "[[adapters.openclaw.skills]]\n"
                    f"{delimiter}\n"
                    + ADAPTER
                    + skill_entry("alpha")
                    + skill_entry("beta")
                )
                output = release_manifest(text, [Path("ai/alpha")])
                self.assertIn("[adapters]\n[[adapters.openclaw.skills]]\n", output)
                self.assertIn('name = "alpha"', output)
                self.assertNotIn('name = "beta"', output)
                self.assertEqual(tomllib.loads(output)["component"]["name"], "os-skills")

    def test_comments_do_not_open_multiline_strings(self) -> None:
        text = (
            "[component]\n"
            'name = "os-skills"\n'
            '# description = """\n'
            + ADAPTER
            + skill_entry("alpha")
        )
        output = release_manifest(text, [Path("ai/alpha")])
        self.assertIn('name = "alpha"', output)
        self.assertEqual(len(tomllib.loads(output)["adapters"]), 1)

    def test_multiline_array_values_are_not_table_headers(self) -> None:
        text = (
            "[component]\n"
            'name = "os-skills"\n'
            "matrix = [\n"
            "  [1, 2],\n"
            "]\n"
            + ADAPTER
            + skill_entry("alpha")
        )
        output = release_manifest(text, [Path("ai/alpha")])
        self.assertIn("  [1, 2],\n", output)
        self.assertEqual(tomllib.loads(output)["component"]["matrix"], [[1, 2]])

    def test_mismatched_quote_pairs_are_rejected(self) -> None:
        for name_line, source_line in (
            ('name = "alpha\'\n', 'source = "{datadir}/skills/alpha/"\n'),
            ('name = "alpha"\n', "source = '{datadir}/skills/alpha/\"\n"),
        ):
            with self.subTest(name_line=name_line, source_line=source_line):
                text = (
                    ADAPTER
                    + "[[adapters.openclaw.skills]]\n"
                    + name_line
                    + source_line
                )
                with self.assertRaisesRegex(
                    ValueError, "invalid OS Skills adapter entry"
                ):
                    release_manifest(text, [Path("ai/alpha")])

    def test_single_quoted_entry_is_accepted(self) -> None:
        text = ADAPTER + skill_entry("alpha", quote="'")
        output = release_manifest(text, [Path("ai/alpha")])
        self.assertIn("name = 'alpha'", output)

    def test_crlf_manifest_entries_are_filtered(self) -> None:
        text = (
            "manifest_version = 2\r\n"
            "[component]\r\n"
            'name = "os-skills"\r\n'
            + ADAPTER.replace("\n", "\r\n")
            + '[[adapters.openclaw.skills]]\r\n'
            'name = "alpha"\r\n'
            'source = "{datadir}/skills/alpha/"\r\n'
            '[[adapters.openclaw.skills]]\r\n'
            'name = "beta"\r\n'
            'source = "{datadir}/skills/beta/"\r\n'
        )
        output = release_manifest(text, [Path("ai/alpha")])
        self.assertIn('name = "alpha"', output)
        self.assertNotIn('name = "beta"', output)
        self.assertEqual(tomllib.loads(output)["component"]["name"], "os-skills")

    def test_top_level_adapters_keys_are_rejected(self) -> None:
        for declaration in (
            "adapters = []\n",
            "adapters.hermes = 1\n",
            '"adapters" = 1\n',
            "skills = []\n",
            "skills.openclaw = []\n",
        ):
            with self.subTest(declaration=declaration):
                with self.assertRaisesRegex(
                    ValueError, "unsupported top-level OS Skills adapter declaration"
                ):
                    release_manifest(
                        declaration + '[component]\nname = "os-skills"\n',
                        [Path("ai/alpha")],
                    )

    def test_unrelated_tables_and_keys_are_preserved(self) -> None:
        text = (
            "manifest_version = 2\n"
            'metadata.skills = ["alpha"]\n'
            "[component]\n"
            'name = "os-skills"\n'
            'version = "1.0.0"\n'
            'skills = ["alpha"]\n'
            "[metadata]\n"
            'skills = ["alpha"]\n'
            "[my-adapters]\n"
            'name = "x"\n'
        )
        self.assertEqual(release_manifest(text, [Path("ai/alpha")]), text)

    def test_unsupported_adapter_declarations_still_fail(self) -> None:
        for header in (
            "[adapters]\n",
            "[adapters.hermes]\n",
            "[adapters.hermes.skills]\n",
            "[[adapters.other.skills]]\n",
            '["adapters"]\n',
        ):
            with self.subTest(header=header):
                with self.assertRaisesRegex(
                    ValueError, "unsupported OS Skills adapter declaration"
                ):
                    release_manifest(header + 'name = "x"\n', [Path("ai/alpha")])

    def test_quoted_adapter_headers_are_parsed_by_key_path(self) -> None:
        text = (
            '[["adapters"]]\n'
            'framework = "openclaw"\n'
            'name = "os-skills-openclaw"\n'
            'display_name = "OS Skills for OpenClaw"\n'
            'adapter_type = "skill_bundle"\n'
            'trust = "first-party"\n'
            'dest = "{datadir}/skills"\n'
            'detect = { binary = "openclaw" }\n'
            '[[adapters."openclaw".skills]]\n'
            'name = "alpha"\n'
            'source = "{datadir}/skills/alpha/"\n'
        )
        output = release_manifest(text, [Path("ai/alpha")])
        self.assertIn('name = "alpha"', output)

    def test_escaped_adapter_keys_are_decoded(self) -> None:
        with self.assertRaisesRegex(
            ValueError, "unsupported top-level OS Skills adapter declaration"
        ):
            release_manifest(
                '"adapt\\u0065rs" = 1\n[component]\nname = "os-skills"\n',
                [Path("ai/alpha")],
            )
        text = (
            '[["adapt\\u0065rs"]]\n'
            'framework = "openclaw"\n'
            'name = "os-skills-openclaw"\n'
            'display_name = "OS Skills for OpenClaw"\n'
            'adapter_type = "skill_bundle"\n'
            'trust = "first-party"\n'
            'dest = "{datadir}/skills"\n'
            'detect = { binary = "openclaw" }\n'
            '[["adapt\\u0065rs".openclaw.skills]]\n'
            'name = "alpha"\n'
            'source = "{datadir}/skills/alpha/"\n'
            '[["adapt\\u0065rs".openclaw.skills]]\n'
            'name = "beta"\n'
            'source = "{datadir}/skills/beta/"\n'
        )
        output = release_manifest(text, [Path("ai/alpha")])
        self.assertIn('name = "alpha"', output)
        self.assertNotIn('name = "beta"', output)

    def test_unicode_line_separators_do_not_split_lines(self) -> None:
        text = (
            "[metadata]\n"
            "# note\u2028[[adapters.openclaw.skills]]\n"
            'name = "beta"\n'
            'source = "{datadir}/skills/beta/"\n'
            "[component]\n"
            'name = "os-skills"\n'
        )
        self.assertEqual(release_manifest(text, [Path("ai/alpha")]), text)
        self.assertEqual(tomllib.loads(text)["component"]["name"], "os-skills")

    def test_trailing_dot_headers_are_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "invalid OS Skills manifest key"):
            release_manifest("[component.]\n", [Path("ai/alpha")])


if __name__ == "__main__":
    unittest.main()
