#!/usr/bin/env python3
"""Regression tests for install-openclaw.sh compatibility wrapper argument handling."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

WRAPPER_SH = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "install-openclaw"
    / "scripts"
    / "install-openclaw.sh"
)
INSTALL_PY = WRAPPER_SH.with_name("install_openclaw.py")


class TestInstallOpenclawWrapper(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bash = shutil.which("bash")
        if not cls.bash:
            raise unittest.SkipTest("bash not available")
        if not WRAPPER_SH.is_file():
            raise unittest.SkipTest(f"missing wrapper: {WRAPPER_SH}")

    def _run_with_stub_python(
        self, argv: list[str], locale: str | None = None
    ) -> tuple[subprocess.CompletedProcess[str], list[str] | None]:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out_json = root / "captured_argv.json"
            bindir = root / "bin"
            bindir.mkdir()
            stub_python = bindir / "python3"
            stub_python.write_text(
                f"#!{sys.executable}\n"
                "import json, os, sys\n"
                "with open(os.environ['CAPTURE_ARGV_PATH'], 'w', encoding='utf-8') as f:\n"
                "    json.dump(sys.argv[1:], f)\n",
                encoding="utf-8",
            )
            stub_python.chmod(0o755)

            env = dict(os.environ)
            env["PATH"] = f"{bindir}{os.pathsep}{env.get('PATH', '')}"
            env["CAPTURE_ARGV_PATH"] = str(out_json)
            if locale is not None:
                env["LC_ALL"] = locale
                env["LANG"] = locale

            proc = subprocess.run(
                [self.bash, str(WRAPPER_SH), *argv],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=30,
            )
            captured = (
                json.loads(out_json.read_text(encoding="utf-8"))
                if out_json.is_file()
                else None
            )
            return proc, captured

    def _run_with_stub_python_bytes(
        self, argv: list[bytes], locale: str | None = None
    ) -> tuple[subprocess.CompletedProcess[bytes], list[str] | None]:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out_json = root / "captured_argv.json"
            bindir = root / "bin"
            bindir.mkdir()
            stub_python = bindir / "python3"
            stub_python.write_text(
                f"#!{sys.executable}\n"
                "import json, os, sys\n"
                "with open(os.environ['CAPTURE_ARGV_PATH'], 'w', encoding='utf-8') as f:\n"
                "    json.dump(sys.argv[1:], f)\n",
                encoding="utf-8",
            )
            stub_python.chmod(0o755)

            env = dict(os.environ)
            env["PATH"] = f"{bindir}{os.pathsep}{env.get('PATH', '')}"
            env["CAPTURE_ARGV_PATH"] = str(out_json)
            if locale is not None:
                env["LC_ALL"] = locale
                env["LANG"] = locale

            proc = subprocess.run(
                [os.fsencode(self.bash), os.fsencode(WRAPPER_SH), *argv],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=30,
            )
            captured = (
                json.loads(out_json.read_text(encoding="utf-8"))
                if out_json.is_file()
                else None
            )
            return proc, captured

    @unittest.skipUnless(os.name == "posix", "raw byte argv requires POSIX")
    def test_raw_single_byte_c1_provider_and_apikey_are_rejected(self) -> None:
        cases = [
            [b"--provider", b"coding\x80"],
            [b"--provider=coding\x80"],
            [b"--provider", b"coding\x85"],
            [b"--provider=coding\x85"],
            [b"--provider", b"coding\x9f"],
            [b"--provider=coding\x9f"],
            [b"--provider", b"\x85"],
            [b"--provider=\x85"],
            [b"--apikey", b"sk-\x80"],
            [b"--apikey=sk-\x80"],
            [b"--apikey", b"sk-\x9f"],
            [b"--apikey=sk-\x9f"],
            [b"--apikey", b"sk\x85key"],
            [b"--apikey=sk\x85key"],
        ]
        for argv in cases:
            with self.subTest(argv=argv):
                proc, captured = self._run_with_stub_python_bytes(argv, locale="C")
                self.assertEqual(proc.returncode, 1, msg=proc.stdout + proc.stderr)
                self.assertIn(b"control characters", proc.stderr)
                self.assertIsNone(captured)

    @unittest.skipUnless(os.name == "posix", "raw byte argv requires POSIX")
    def test_raw_utf8_c1_is_rejected_and_valid_bytes_are_forwarded(self) -> None:
        for argv in (
            [b"--provider", b"coding\xc2\x80"],
            [b"--provider=coding\xc2\x9f"],
            [b"--apikey", b"sk-\xc2\x80"],
            [b"--apikey=sk\xc2\x9fkey"],
        ):
            with self.subTest(argv=argv):
                proc, captured = self._run_with_stub_python_bytes(argv, locale="C")
                self.assertEqual(proc.returncode, 1, msg=proc.stdout + proc.stderr)
                self.assertIn(b"control characters", proc.stderr)
                self.assertIsNone(captured)

        proc, captured = self._run_with_stub_python_bytes(
            [b"--provider", b"coding", b"--apikey", b"sk-ok"], locale="C"
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        self.assertEqual(captured[1:], ["--billing", "coding", "--api-key", "sk-ok"])

        proc, captured = self._run_with_stub_python_bytes(
            [b"--provider", b"\xe3\x80\x80token-plan", b"--apikey", b"sk-ok"],
            locale="C",
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        self.assertEqual(captured[1:], ["--billing", "token", "--api-key", "sk-ok"])

        proc, captured = self._run_with_stub_python_bytes(
            [b"--provider", b"caf\xc3\xa9", b"--apikey", b"sk-ok"], locale="C"
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        self.assertEqual(captured[1:], ["--provider-id", "caf\u00e9", "--api-key", "sk-ok"])

        proc, captured = self._run_with_stub_python_bytes(
            [b"--apikey", b"\tsk-padded "], locale="C"
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        self.assertEqual(captured[1:], ["--api-key", "\tsk-padded "])

    def test_equals_syntax_for_apikey_and_provider_aliases(self) -> None:
        cases = [
            (["--apikey=sk-eq-1", "--provider=aliyun"], ["--api-key", "sk-eq-1", "--billing", "payg"]),
            (["--apikey=sk-eq-2", "--provider=coding-plan"], ["--api-key", "sk-eq-2", "--billing", "coding"]),
            (["--apikey=sk-eq-3", "--provider=token"], ["--api-key", "sk-eq-3", "--billing", "token"]),
            (["--apikey=sk-eq-4", "--provider=custom-gw"], ["--api-key", "sk-eq-4", "--provider-id", "custom-gw"]),
            (["--apikey=sk-eq-5", "--provider=standard"], ["--api-key", "sk-eq-5", "--billing", "payg"]),
            (["--apikey=sk-eq-6", "--provider=postpaid"], ["--api-key", "sk-eq-6", "--billing", "payg"]),
            (["--apikey=sk-eq-7", "--provider=  PAYG  "], ["--api-key", "sk-eq-7", "--billing", "payg"]),
            (["--apikey=sk-eq-8", "--provider=Coding-Plan"], ["--api-key", "sk-eq-8", "--billing", "coding"]),
            (["--apikey=sk-eq-9", "--provider=TOKEN-PLAN"], ["--api-key", "sk-eq-9", "--billing", "token"]),
            (["--apikey=sk-eq-10", "--provider=MyCustomGW"], ["--api-key", "sk-eq-10", "--provider-id", "MyCustomGW"]),
            (["--apikey=sk-sp-eq-11", "--provider=bailian-coding-plan"], ["--api-key", "sk-sp-eq-11", "--billing", "coding"]),
            (["--apikey=sk-sp-eq-12", "--provider=bailian-token-plan"], ["--api-key", "sk-sp-eq-12", "--billing", "token"]),
        ]
        for raw_args, expected_tail in cases:
            with self.subTest(raw_args=raw_args):
                proc, captured = self._run_with_stub_python(raw_args)
                self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                self.assertIsNotNone(captured)
                self.assertEqual(Path(captured[0]).resolve(), INSTALL_PY.resolve())
                self.assertEqual(captured[1:], expected_tail)

    def test_separate_token_syntax_preserved(self) -> None:
        proc, captured = self._run_with_stub_python(
            ["--apikey", "sk-sep", "--provider", "coding", "--dry-run"]
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertEqual(
            captured[1:], ["--api-key", "sk-sep", "--billing", "coding", "--dry-run"]
        )

    def test_empty_equals_values_fail_closed(self) -> None:
        for flag in ("--apikey=", "--provider="):
            with self.subTest(flag=flag):
                proc, captured = self._run_with_stub_python([flag])
                self.assertNotEqual(proc.returncode, 0)
                self.assertIsNone(captured)
                self.assertIn("missing value", proc.stderr)

    def test_missing_separate_values_fail_closed(self) -> None:
        for flag in ("--apikey", "--provider"):
            with self.subTest(flag=flag):
                proc, captured = self._run_with_stub_python([flag])
                self.assertNotEqual(proc.returncode, 0)
                self.assertIsNone(captured)
                self.assertIn("missing value", proc.stderr)

    def test_zero_arguments_invokes_python_cleanly(self) -> None:
        proc, captured = self._run_with_stub_python([])
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIsNotNone(captured)
        self.assertEqual(Path(captured[0]).resolve(), INSTALL_PY.resolve())
        self.assertEqual(captured[1:], [])

    def test_end_of_options_marker_stops_wrapper_translation(self) -> None:
        proc, captured = self._run_with_stub_python(
            ["--provider=coding", "--", "--apikey=literal", "--provider=literal"]
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertEqual(
            captured[1:],
            ["--billing", "coding", "--apikey=literal", "--provider=literal"],
        )

    def test_bare_end_of_options_marker_invokes_python_cleanly(self) -> None:
        proc, captured = self._run_with_stub_python(["--"])
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertEqual(captured[1:], [])

    def test_real_python_accepts_help_after_end_of_options_marker(self) -> None:
        proc = subprocess.run(
            [self.bash, str(WRAPPER_SH), "--", "--help"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("--billing", proc.stdout)

    def test_real_python_accepts_translated_equals_args_with_help(self) -> None:
        proc = subprocess.run(
            [self.bash, str(WRAPPER_SH), "--apikey=sk-demo", "--provider=coding", "--help"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("--billing", proc.stdout)


    def _run_real_wrapper(self, provider: str, api_key: str, locale: str | None = None) -> dict:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "openclaw.json"
            env = dict(os.environ)
            env["HOME"] = str(root)
            if locale is not None:
                env["LC_ALL"] = locale
                env["LANG"] = locale
            proc = subprocess.run(
                [
                    self.bash, str(WRAPPER_SH),
                    "--provider", provider,
                    "--apikey", api_key,
                    "--config", str(config),
                    "--skip-preflight", "--skip-gateway", "--skip-install-openclaw",
                ],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
            return json.loads(config.read_text(encoding="utf-8"))

    def test_bailian_plan_provider_ids_keep_their_plan_base_url(self) -> None:
        """Documented provider ids must not fall back to the pay-as-you-go URL."""
        cases = [
            ("bailian-coding-plan", "sk-sp-{{SECRET_9uap2tx6}}", "https://coding.dashscope.aliyuncs.com/apps/anthropic"),
            ("bailian-token-plan", "sk-sp-{{SECRET_9uap2tx6}}", "https://token-plan.cn-beijing.maas.aliyuncs.com/apps/anthropic"),
        ]
        for provider, api_key, expected_base_url in cases:
            with self.subTest(provider=provider):
                config = self._run_real_wrapper(provider, api_key)
                providers = config["models"]["providers"]
                self.assertEqual(list(providers), [provider])
                self.assertEqual(providers[provider]["baseUrl"], expected_base_url)


    def test_unicode_space_padded_aliases_classify_in_the_c_locale(self) -> None:
        """bash [:space:] is ASCII-only under LC_ALL=C; the Python side is not."""
        cases = [
            ("\u00a0coding-plan", ["--api-key", "sk-ws-1", "--billing", "coding"]),
            ("\u3000token-plan", ["--api-key", "sk-ws-2", "--billing", "token"]),
            ("bailian-coding-plan\u00a0", ["--api-key", "sk-ws-3", "--billing", "coding"]),
        ]
        for provider, expected_tail in cases:
            for locale in ("C", "en_US.UTF-8"):
                with self.subTest(provider=provider, locale=locale):
                    proc, captured = self._run_with_stub_python(
                        ["--apikey", expected_tail[1], f"--provider={provider}"], locale=locale
                    )
                    self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
                    self.assertEqual(captured[1:], expected_tail)

    def test_mixed_ascii_and_unicode_padding_classifies_in_the_c_locale(self) -> None:
        """Peeling must mix ASCII and Unicode whitespace, not run one pass of each."""
        cases = [
            ("\u00a0 coding-plan", ["--api-key", "sk-mix-1", "--billing", "coding"]),
            ("token-plan \u3000", ["--api-key", "sk-mix-2", "--billing", "token"]),
            (" \u3000bailian-coding-plan\u00a0 ", ["--api-key", "sk-mix-3", "--billing", "coding"]),
        ]
        for provider, expected_tail in cases:
            for locale in ("C", "en_US.UTF-8"):
                with self.subTest(provider=provider, locale=locale):
                    proc, captured = self._run_with_stub_python(
                        ["--apikey", expected_tail[1], f"--provider={provider}"], locale=locale
                    )
                    self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
                    self.assertEqual(captured[1:], expected_tail)

    def test_whitespace_only_provider_value_is_rejected(self) -> None:
        for value in ("\u3000", "\u00a0", " \t ", "\u001c\u001d", "\u00a0 \u3000", "\u001c \u00a0"):
            with self.subTest(value=value):
                proc, captured = self._run_with_stub_python(
                    [f"--provider={value}", "--apikey", "sk-ws-4"], locale="C"
                )
                self.assertNotEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
                self.assertIn("missing value for --provider", proc.stderr)
                self.assertIsNone(captured)

    def test_whitespace_only_apikey_value_is_rejected(self) -> None:
        for value in ("   ", "\t", "\u00a0", "\u3000", " \u00a0 "):
            for argv in (["--apikey", value], [f"--apikey={value}"]):
                with self.subTest(argv=argv):
                    proc, captured = self._run_with_stub_python(argv, locale="C")
                    self.assertEqual(proc.returncode, 1, msg=proc.stdout + proc.stderr)
                    self.assertIn("missing value for --apikey", proc.stderr)
                    self.assertIsNone(captured)

    def test_provider_alias_with_embedded_or_trailing_control_chars_is_rejected(self) -> None:
        for value in ("coding\n", "\ncoding", "payg\r", "token\x1c", "custom\n"):
            for argv in (["--provider", value], [f"--provider={value}"]):
                with self.subTest(argv=argv):
                    proc, captured = self._run_with_stub_python(argv, locale="C")
                    self.assertEqual(proc.returncode, 1, msg=proc.stdout + proc.stderr)
                    self.assertIn("control characters", proc.stderr)
                    self.assertIsNone(captured)

    def test_provider_rejects_c0_c1_and_del_control_chars(self) -> None:
        for value in ("coding\x01", "coding\x1b", "coding\x7f", "coding\x80", "coding\x9f", "coding\x85"):
            for argv in (["--provider", value], [f"--provider={value}"]):
                with self.subTest(argv=argv):
                    proc, captured = self._run_with_stub_python(argv, locale="C")
                    self.assertEqual(proc.returncode, 1, msg=proc.stdout + proc.stderr)
                    self.assertIn("control characters", proc.stderr)
                    self.assertIsNone(captured)

    def test_apikey_rejects_embedded_c0_c1_and_del_control_chars(self) -> None:
        for value in ("sk-\x01", "sk-\x1b", "sk-\x7f", "sk-\x80", "sk-\x9f", "sk\x85key"):
            for argv in (["--apikey", value], [f"--apikey={value}"]):
                with self.subTest(argv=argv):
                    proc, captured = self._run_with_stub_python(argv, locale="C")
                    self.assertEqual(proc.returncode, 1, msg=proc.stdout + proc.stderr)
                    self.assertIn("control characters", proc.stderr)
                    self.assertIsNone(captured)

    def test_c1_whitespace_only_values_still_report_missing_value(self) -> None:
        for argv in (["--provider", "\x85"], ["--provider=\x85"], ["--apikey", "\x85"], ["--apikey=\x85"]):
            with self.subTest(argv=argv):
                proc, captured = self._run_with_stub_python(argv, locale="C")
                self.assertEqual(proc.returncode, 1, msg=proc.stdout + proc.stderr)
                self.assertIn("missing value", proc.stderr)
                self.assertIsNone(captured)

    def test_apikey_leading_and_trailing_whitespace_is_still_forwarded(self) -> None:
        proc, captured = self._run_with_stub_python(["--apikey", "\tsk-padded "], locale="C")
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        self.assertEqual(captured[1:], ["--api-key", "\tsk-padded "])

    def test_unicode_space_padded_alias_keeps_its_plan_endpoint_in_the_c_locale(self) -> None:
        config = self._run_real_wrapper("\u00a0coding-plan", "sk-sp-{{SECRET_9uap2tx6}}", locale="C")
        providers = config["models"]["providers"]
        self.assertEqual(list(providers), ["bailian-coding-plan"])
        self.assertEqual(
            providers["bailian-coding-plan"]["baseUrl"],
            "https://coding.dashscope.aliyuncs.com/apps/anthropic",
        )

    def test_dash_prefixed_apikey_uses_attached_form(self) -> None:
        for raw, expected in [
            (["--apikey=-key-fixture"], ["--api-key=-key-fixture"]),
            (["--apikey", "-key-fixture"], ["--api-key=-key-fixture"]),
        ]:
            with self.subTest(raw=raw):
                proc, captured = self._run_with_stub_python(raw)
                self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                self.assertEqual(captured[1:], expected)

    def test_dash_prefixed_provider_uses_attached_form(self) -> None:
        for raw, expected in [
            (["--provider=-custom"], ["--provider-id=-custom"]),
            (["--provider", "-custom"], ["--provider-id=-custom"]),
        ]:
            with self.subTest(raw=raw):
                proc, captured = self._run_with_stub_python(raw)
                self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                self.assertEqual(captured[1:], expected)

    def test_dash_prefixed_equals_and_separate_forms_match(self) -> None:
        for value in ("-custom", "--", "-h", "--help", "-123"):
            with self.subTest(value=value):
                eq_proc, eq_captured = self._run_with_stub_python([f"--provider={value}"])
                sep_proc, sep_captured = self._run_with_stub_python(["--provider", value])
                self.assertEqual(eq_proc.returncode, 0, msg=eq_proc.stderr)
                self.assertEqual(sep_proc.returncode, 0, msg=sep_proc.stderr)
                self.assertEqual(eq_captured[1:], sep_captured[1:])

    def test_normal_values_keep_separate_tokens(self) -> None:
        for raw, expected in [
            (["--apikey=key-fixture", "--provider=custom"], ["--api-key", "key-fixture", "--provider-id", "custom"]),
            (["--apikey", "key-fixture", "--provider", "coding"], ["--api-key", "key-fixture", "--billing", "coding"]),
        ]:
            with self.subTest(raw=raw):
                proc, captured = self._run_with_stub_python(raw)
                self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                self.assertEqual(captured[1:], expected)

    def test_dash_prefixed_values_preserve_other_flags(self) -> None:
        for raw, expected in [
            (["--apikey=-key-fixture", "--provider=-custom", "--dry-run"], ["--api-key=-key-fixture", "--provider-id=-custom", "--dry-run"]),
            (["--apikey=-key-fixture", "--provider=-custom", "--region", "singapore"], ["--api-key=-key-fixture", "--provider-id=-custom", "--region", "singapore"]),
        ]:
            with self.subTest(raw=raw):
                proc, captured = self._run_with_stub_python(raw)
                self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                self.assertEqual(captured[1:], expected)

    def test_dash_prefixed_values_with_end_of_options_marker(self) -> None:
        for raw, expected in [
            (["--provider=-custom", "--", "--apikey=literal"], ["--provider-id=-custom", "--apikey=literal"]),
            (["--apikey=-key-fixture", "--provider=-custom", "--", "--help"], ["--api-key=-key-fixture", "--provider-id=-custom", "--help"]),
        ]:
            with self.subTest(raw=raw):
                proc, captured = self._run_with_stub_python(raw)
                self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                self.assertEqual(captured[1:], expected)

    def test_real_python_accepts_dash_prefixed_values(self) -> None:
        for raw in (["--apikey=-key-fixture", "--provider=-custom", "--help"], ["--apikey", "-key-fixture", "--provider", "-custom", "--help"]):
            with self.subTest(raw=raw):
                proc = subprocess.run(
                    [self.bash, str(WRAPPER_SH), *raw],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
                self.assertIn("--billing", proc.stdout)

class TestInstallOpenclawWrapperMissingValueMessages(unittest.TestCase):
    """A missing --apikey/--provider value prints the same clean message as --flag=."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.bash = shutil.which("bash")
        if not cls.bash:
            raise unittest.SkipTest("bash not available")

    def _run(self, argv: list[str]) -> tuple[subprocess.CompletedProcess[str], bool]:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            marker = root / "python-invoked"
            bindir = root / "bin"
            bindir.mkdir()
            stub = bindir / "python3"
            stub.write_text(
                f"#!{sys.executable}\n"
                "import os\n"
                "open(os.environ['WRAPPER_MARKER'], 'w').close()\n",
                encoding="utf-8",
            )
            stub.chmod(0o755)
            env = dict(os.environ)
            env["PATH"] = f"{bindir}{os.pathsep}{env.get('PATH', '')}"
            env["WRAPPER_MARKER"] = str(marker)
            proc = subprocess.run(
                [self.bash, str(WRAPPER_SH), *argv],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=30,
            )
            return proc, marker.exists()

    def test_missing_separate_value_matches_empty_equals_message(self) -> None:
        for flag in ("--apikey", "--provider"):
            with self.subTest(flag=flag):
                separate, invoked_sep = self._run([flag])
                equals, invoked_eq = self._run([flag + "="])
                self.assertEqual(separate.returncode, 1, separate.stderr)
                self.assertEqual(equals.returncode, 1, equals.stderr)
                self.assertEqual(separate.stderr.strip(), f"missing value for {flag}")
                self.assertEqual(separate.stderr, equals.stderr)
                self.assertFalse(invoked_sep)
                self.assertFalse(invoked_eq)

    def test_missing_value_has_no_shell_line_diagnostic(self) -> None:
        for flag in ("--apikey", "--provider"):
            with self.subTest(flag=flag):
                proc, invoked = self._run(["--skip-install-openclaw", flag])
                self.assertEqual(proc.returncode, 1, proc.stderr)
                self.assertNotIn("install-openclaw.sh: line", proc.stderr)
                self.assertNotIn("parameter null", proc.stderr)
                self.assertEqual(proc.stdout, "")
                self.assertFalse(invoked)

    def test_empty_separate_value_is_rejected_like_a_missing_one(self) -> None:
        for flag in ("--apikey", "--provider"):
            with self.subTest(flag=flag):
                proc, invoked = self._run([flag, ""])
                self.assertEqual(proc.returncode, 1, proc.stderr)
                self.assertEqual(proc.stderr.strip(), f"missing value for {flag}")
                self.assertFalse(invoked)

    def test_present_separate_values_still_reach_python(self) -> None:
        proc, invoked = self._run(["--apikey", "sk-test-value", "--provider", "aliyun"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(invoked)


if __name__ == "__main__":
    unittest.main(verbosity=2)
