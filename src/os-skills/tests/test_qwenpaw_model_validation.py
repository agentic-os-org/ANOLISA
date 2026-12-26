"""Offline checks for the QwenPaw installer's model argument."""

from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path

SETUP = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "install-qwenpaw"
    / "scripts"
    / "setup.sh"
)
BASH = shutil.which("bash")
INVALID = "错误: 模型名称 不能包含空白或控制字符，请检查\n"
BLANK = "错误: 模型名称不能为空白字符，请检查\n"
PADDING = " \t\r\n"


def validation_script() -> str:
    """Run the real argument helpers without loading installation commands."""
    source = SETUP.read_text(encoding="utf-8")
    start = source.index("_has_forbidden_control() {")
    end = source.index('\nif [ "$#"', start)
    return source[start:end] + """
original_locale="$LC_ALL"
trap '[[ "$LC_ALL" == "$original_locale" ]] || exit 99' EXIT
_set_model_name "$@"
printf '%s' "$MODEL_NAME"
"""


def utf8_locale() -> str:
    if not shutil.which("locale"):
        raise unittest.SkipTest("locale is unavailable")
    locales = subprocess.check_output(["locale", "-a"], text=True, timeout=5)
    for name in sorted(locales.splitlines()):
        if name.lower().replace("-", "").endswith(".utf8"):
            return name
    raise unittest.SkipTest("no UTF-8 locale installed")


@unittest.skipUnless(BASH, "bash is required")
class ModelValidationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.script = validation_script()

    def run_model(
        self, *args: str, locale: str = "C"
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [BASH, "-eu", "-c", self.script, "model-check", *args],
            env={"HOME": "/dev/null", "PATH": "/dev/null", "LC_ALL": locale},
            capture_output=True,
            encoding="utf-8",
            timeout=5,
        )

    def assert_model(self, expected: str, *args: str, locale: str = "C") -> None:
        result = self.run_model(*args, locale=locale)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(result.stdout, expected)

    def assert_rejected(
        self, raw: str, diagnostic: str = INVALID, locale: str = "C"
    ) -> None:
        result = self.run_model(raw, locale=locale)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, diagnostic)

    def test_default_only_for_omitted_or_empty_argument(self) -> None:
        self.assert_model("qwen3-max")
        self.assert_model("qwen3-max", "")
        for raw in (*PADDING, PADDING * 2):
            with self.subTest(raw=ascii(raw)):
                self.assert_rejected(raw, BLANK)

    def test_model_identifiers_round_trip(self) -> None:
        for name in (
            "qwen3-235b-a22b-thinking-2507",
            "deepseek-v3.2",
            "provider/model:2026-01",
            "模型-一",
            "试验-🚀",
            "cafe\u0301",
            "👩\u200d💻",
        ):
            with self.subTest(name=name):
                self.assert_model(name, name)
                self.assert_model(name, PADDING + name + PADDING)

    def test_internal_ascii_whitespace(self) -> None:
        for char in PADDING:
            with self.subTest(char=ascii(char)):
                self.assert_rejected(f" qwen{char}max\t")

    def test_unicode_spaces_in_all_positions(self) -> None:
        spaces = [chr(n) for n in range(0xA0, 0x3001) if chr(n).isspace()]
        # U+200B is a format character outside Unicode White_Space.
        for char in [*spaces, "\u200b"]:
            for raw in (char, char + "a", "a" + char, f"a{char}b"):
                with self.subTest(raw=ascii(raw)):
                    self.assert_rejected(raw)

    def test_control_characters(self) -> None:
        # NUL cannot occur in argv. HT, LF and CR are covered as padding.
        for n in (*range(1, 32), *range(0x7F, 0xA0)):
            char = chr(n)
            if char not in PADDING:
                with self.subTest(codepoint=f"U+{n:04X}"):
                    self.assert_rejected(f"qwen{char}max")

    def test_forbidden_characters_are_rejected_before_trimming(self) -> None:
        for char in ("\v", "\f", "\x1c", "\x7f", "\x85", "\xa0", "\u200b", "\u3000"):
            for raw in (f" \t{char}model", f"model{char}\r\n", f" {char}\t"):
                with self.subTest(raw=ascii(raw)):
                    self.assert_rejected(raw)

    def test_neighbors_of_forbidden_sequences_are_preserved(self) -> None:
        neighbors = "\u00a1\u167f\u1681\u1fff\u200c\u2027\u2030\u205e\u2fff\u3001"
        for char in neighbors:
            with self.subTest(codepoint=f"U+{ord(char):04X}"):
                name = f"a{char}b"
                self.assert_model(name, name)

    def test_utf8_locale_and_caller_locale_restoration(self) -> None:
        locale = utf8_locale()
        self.assert_model("模型-🚀", "\t模型-🚀 ", locale=locale)
        for char in ("\u0081", "\u009f", "\u00a0", "\u200b", "\u3000"):
            with self.subTest(char=ascii(char), locale=locale):
                self.assert_rejected(f"模型{char}🚀", locale=locale)

    def run_setup(self, *args: str) -> subprocess.CompletedProcess[str]:
        # Inert positional arguments exercise the CLI without a working
        # installer. No external command can be resolved via PATH.
        return subprocess.run(
            [BASH, str(SETUP), *args],
            env={"HOME": "/dev/null", "PATH": "/dev/null", "LC_ALL": "C"},
            capture_output=True,
            encoding="utf-8",
            timeout=5,
        )

    def test_invalid_model_stops_before_install(self) -> None:
        for name in ("\u3000", "a\u00a0b", "\u200bmodel", "model\u0085", " \t"):
            with self.subTest(name=ascii(name)):
                result = self.run_setup("one", "two", "three", name)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, "")
                self.assertEqual(result.stderr, BLANK if name == " \t" else INVALID)

    def test_invalid_credentials_stop_before_install(self) -> None:
        fields = (
            ("百炼 API Key", "sk-one", "two", "three"),
            ("钉钉 Client ID", "sk-one", "two", "three"),
            ("钉钉 Client Secret", "sk-one", "two", "three"),
        )
        for index, (field, *args) in enumerate(fields):
            for value in ("a\u00a0b", "a\u200bb", "a\u0085b", "a b"):
                with self.subTest(field=field, value=ascii(value)):
                    argv = list(args)
                    argv[index] = value
                    result = self.run_setup(*argv)
                    self.assertEqual(result.returncode, 1)
                    self.assertEqual(result.stdout, "")
                    self.assertEqual(
                        result.stderr,
                        f"错误: {field} 不能包含空白或控制字符，请检查\n",
                    )


if __name__ == "__main__":
    unittest.main()
