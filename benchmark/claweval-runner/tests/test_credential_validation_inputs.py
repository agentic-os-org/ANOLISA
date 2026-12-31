"""Single-line input rules shared by ClawEval's model configuration and probes."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    from credential_validation import CredentialError, clean_credential


BREAKS = ("\u2028", "\u2029")
FIELDS = {
    "--api-key": "fixture-key",
    "judge.base_url": "https://example.invalid/v1",
    "MODEL_ID": "provider/model",
}


class TestCredentialInputs(unittest.TestCase):
    def assert_rejected(self, field: str, value: str) -> None:
        with self.assertRaises(CredentialError) as error:
            clean_credential(field, value)
        # Only the trusted field label may be interpolated into a diagnostic.
        self.assertEqual(
            str(error.exception),
            f"{field} must not contain whitespace, control, or format characters",
        )

    def test_line_breaks_at_either_edge(self) -> None:
        for field, text in FIELDS.items():
            for boundary in BREAKS:
                for value in (boundary + text, text + boundary):
                    with self.subTest(field=field, value=value):
                        self.assert_rejected(field, value)

    def test_separator_only_is_not_a_missing_field(self) -> None:
        for value in (
            "\u2028",
            "\u2029",
            "\u2028\u2029",
            " \u2029\u2028 ",
            "\u00a0\u2028\u3000",
            "\u2002\u2029\u2003",
        ):
            with self.subTest(value=value):
                self.assert_rejected("JUDGE_BASE_URL", value)

    def test_space_padding_cannot_hide_a_break(self) -> None:
        for padding in (" ", "\u00a0", "\u2009", "\u3000 "):
            for boundary in BREAKS:
                prefix = padding + boundary + padding
                for value in (prefix + "model", "model" + prefix):
                    with self.subTest(value=value):
                        self.assert_rejected("--model-id", value)

    def test_breaks_in_long_values_are_not_truncated(self) -> None:
        text = "a" * 8192
        for boundary in BREAKS:
            for index in (0, len(text) // 2, len(text)):
                with self.subTest(boundary=boundary, index=index):
                    value = text[:index] + boundary + text[index:]
                    self.assert_rejected("api_key", value)
        self.assertEqual(clean_credential("api_key", text), text)

    def test_all_splitlines_boundaries_are_invalid_in_populated_fields(self) -> None:
        # CR, LF, and tab retain a special meaning only in wholly blank inputs.
        boundaries = (
            "\n",
            "\r",
            "\r\n",
            "\v",
            "\f",
            "\x1c",
            "\x1d",
            "\x1e",
            "\x85",
            *BREAKS,
        )
        for boundary in boundaries:
            for index in range(3):
                with self.subTest(boundary=boundary, index=index):
                    value = "ab"[:index] + boundary + "ab"[index:]
                    self.assert_rejected("model_id", value)

    def test_blank_exception_stays_narrow(self) -> None:
        for value in (None, "", "  ", "\t", "\r\n", " \r\t\n "):
            with self.subTest(value=value):
                self.assertEqual(clean_credential("api_key", value), "")

        for extra in ("\v", "\f", "\x1f", "\x85", "\u00a0", *BREAKS):
            with self.subTest(extra=extra):
                self.assert_rejected("api_key", "\t" + extra + "\r\n")

    def test_space_separators_remain_valid_only_as_padding(self) -> None:
        spaces = (
            " ",
            "\u00a0",
            "\u1680",
            *(chr(code) for code in range(0x2000, 0x200B)),
            "\u202f",
            "\u205f",
            "\u3000",
        )
        for space in spaces:
            with self.subTest(space=space):
                clean = clean_credential("model_id", space + "ab" + space)
                self.assertEqual(clean, "ab")
                self.assertEqual(clean_credential("model_id", space), "")
                self.assert_rejected("model_id", "a" + space + "b")

    def test_nonprinting_characters_still_fail_before_trimming(self) -> None:
        for character in ("\x00", "\x7f", "\u200b", "\ufeff", "\ud800", "\udfff"):
            for text in ("", "fixture"):
                with self.subTest(character=character, text=text):
                    self.assert_rejected("api_key", " " + text + character + " ")

    def test_opaque_text_is_preserved_without_unicode_normalization(self) -> None:
        for text in (
            "org/mod\u00e8le",
            "org/mode\u0300le",
            "\u6a21\u578b/v2",
            "model-\U0001f680",
            r"literal\u2028",
            "https://example.invalid/a%20b",
        ):
            with self.subTest(text=text):
                actual = clean_credential("field", "  " + text + "  ")
                self.assertEqual(actual, text)
                self.assertEqual(clean_credential("field", actual), text)

    def test_non_strings_are_never_coerced_or_echoed(self) -> None:
        for value in (False, 0, b"fixture", ["a\u2028"], {"name": "b\u2029"}):
            with self.subTest(kind=type(value)):
                with self.assertRaises(CredentialError) as error:
                    clean_credential("judge.api_key", value)
                self.assertEqual(
                    str(error.exception),
                    f"judge.api_key must be a string, got {type(value).__name__}",
                )

    def test_error_type_and_message_never_echo_secret(self) -> None:
        cases = (
            ("api_key", "sk-\u2028secret"),
            ("JUDGE_BASE_URL", "\u2029https://example.invalid"),
            ("model_id", "org\u2029model"),
        )
        for field, value in cases:
            with self.subTest(field=field):
                with self.assertRaises(CredentialError) as error:
                    clean_credential(field, value)
                self.assertIsInstance(error.exception, ValueError)
                self.assertIn(field, str(error.exception))
                self.assertNotIn("secret", str(error.exception))
                self.assertNotIn("https://", str(error.exception))

    def test_forbidden_categories_are_rejected_in_every_position(self) -> None:
        samples = (("\x00", "Cc"), ("\u200b", "Cf"), ("\ud800", "Cs"), ("\u2028", "Zl"), ("\u2029", "Zp"))
        for character, category in samples:
            for position in range(3):
                value = "ab"[:position] + character + "ab"[position:]
                with self.subTest(category=category, position=position):
                    self.assert_rejected("model_id", value)

    def test_ascii_space_padding_is_still_trimmed_for_valid_values(self) -> None:
        for padding in (" ", "  ", "   "):
            for text in ("key", "org/model", "https://example.invalid/v1"):
                with self.subTest(padding=padding, text=text):
                    self.assertEqual(clean_credential("field", padding + text + padding), text)
        for value in ("\tkey", "key\t", " \tkey\t "):
            with self.subTest(value=value):
                self.assert_rejected("field", value)
