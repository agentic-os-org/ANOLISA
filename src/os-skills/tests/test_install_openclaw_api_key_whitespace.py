#!/usr/bin/env python3
"""Regression tests for OpenClaw API key whitespace stripping and validation.

Verifies `_clean_api_key`, `resolve_api_key`, `validate_api_key_for_billing`,
`build_config`, and `preflight_model_call` trim surrounding whitespace, treat
whitespace-only candidates as empty, and reject embedded whitespace or control
characters (`\\r`, `\\n`, `\\x00`, etc.) without echoing raw secrets in errors.
"""

from __future__ import annotations

import importlib.util
import io
import os
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.dont_write_bytecode = True
SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-openclaw/scripts/install_openclaw.py"


def _load_installer():
    spec = importlib.util.spec_from_file_location("install_openclaw_apikey_ws", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class TestOpenClawApiKeyWhitespace(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.ioc = _load_installer()

    def _parse_args(self, *extra_argv: str):
        with patch.object(sys, "argv", ["install_openclaw.py", *extra_argv]):
            return self.ioc.parse_args()

    def test_clean_api_key_strips_edges_and_treats_blank_as_empty(self) -> None:
        for raw, expected in (
            (None, ""), ("", ""), ("   \t\r\n  ", ""),
            ("  api-key-fixture\r\n\t ", "api-key-fixture"), ("\u00a0api-key-fixture\u00a0", "api-key-fixture"),
        ):
            self.assertEqual(self.ioc._clean_api_key(raw), expected)

    def test_clean_api_key_rejects_internal_whitespace_and_control_chars_without_echo(self) -> None:
        for raw, leak_probe in (
            ("secret-a secret-b", "secret-a"), ("secret-tab\tfragment", "secret-tab"),
            ("secret-lf\nX-Injected: 1", "X-Injected"), ("secret-crlf\r\nX-Injected: 2", "secret-crlf"),
            ("secret-cr\rfragment", "secret-cr"), ("secret-nbsp\u00a0fragment", "secret-nbsp"),
            ("secret-nul\x00fragment", "secret-nul"), ("\x00leading-nul-secret", "leading-nul-secret"),
            ("trailing-nul-secret\x00", "trailing-nul-secret"), ("secret-esc\x1bfragment", "secret-esc"),
            ("secret-del\x7ffragment", "secret-del"), ("  \x00  ", "\x00"),
            ("secret-c1\x80fragment", "secret-c1"), ("secret-c1\x9ffragment", "secret-c1"),
            ("secret-nel\x85fragment", "secret-nel"),
            ("secret-raw\udc80fragment", "secret-raw"),
            ("secret-raw\udc9ffragment", "secret-raw"),
        ):
            with self.subTest(raw=raw), self.assertRaises(SystemExit) as raised:
                self.ioc._clean_api_key(raw, source="environment variable TEST_KEY")
            msg = str(raised.exception)
            self.assertIn("TEST_KEY", msg)
            self.assertIn("whitespace or control characters", msg)
            self.assertNotIn(leak_probe, msg)

    def test_resolve_api_key_env_strips_rejects_blank_and_rejects_control_chars(self) -> None:
        plan = self.ioc.BILLING_PLANS["payg"]
        args = self._parse_args("--api-key-env", "CUSTOM_OC_KEY")
        with patch.dict(os.environ, {"CUSTOM_OC_KEY": " \t custom-key-fixture \r\n"}, clear=True):
            self.assertEqual(self.ioc.resolve_api_key(args, plan), "custom-key-fixture")
        with patch.dict(os.environ, {"CUSTOM_OC_KEY": "   \t\r\n  "}, clear=True), self.assertRaises(SystemExit) as raised:
            self.ioc.resolve_api_key(args, plan)
        self.assertIn("Environment variable CUSTOM_OC_KEY is empty or missing", str(raised.exception))
        with patch.dict(os.environ, {"CUSTOM_OC_KEY": "tok-one\r\ntok-two"}, clear=True), self.assertRaises(SystemExit) as raised:
            self.ioc.resolve_api_key(args, plan)
        msg = str(raised.exception)
        self.assertIn("CUSTOM_OC_KEY", msg)
        self.assertTrue("tok-one" not in msg and "tok-two" not in msg)

    def test_resolve_api_key_blank_fallthrough_and_malformed_fail_fast(self) -> None:
        coding_plan = self.ioc.BILLING_PLANS["coding"]
        args = self._parse_args("--billing", "coding", "--api-key", "   \t\n  ")
        with patch.dict(os.environ, {"CODING_PLAN_API_KEY": " \r\n ", "BAILIAN_API_KEY": " sk-sp-01 \r\n"}, clear=True):
            self.assertEqual(self.ioc.resolve_api_key(args, coding_plan), "sk-sp-01")
        with patch.dict(os.environ, {"CODING_PLAN_API_KEY": "   ", "BAILIAN_API_KEY": "\t\n"}, clear=True), self.assertRaises(SystemExit) as raised:
            self.ioc.resolve_api_key(args, coding_plan)
        self.assertIn("API key is required.", str(raised.exception))
        malformed = self._parse_args("--api-key", "malformed-a malformed-b")
        with patch.dict(os.environ, {"BAILIAN_API_KEY": "fallback-key-fixture"}, clear=True), self.assertRaises(SystemExit) as raised:
            self.ioc.resolve_api_key(malformed, self.ioc.BILLING_PLANS["payg"])
        msg = str(raised.exception)
        self.assertIn("--api-key", msg)
        self.assertTrue("malformed-a" not in msg and "malformed-b" not in msg)

    def test_validate_api_key_for_billing_normalizes_whitespace_for_direct_callers(self) -> None:
        coding_plan = self.ioc.BILLING_PLANS["coding"]
        with self.assertRaises(SystemExit) as raised:
            self.ioc.validate_api_key_for_billing("coding", "  sk-payg-01\r\n", coding_plan)
        self.assertIn("Coding Plan dedicated key", str(raised.exception))
        self.ioc.validate_api_key_for_billing("coding", "  sk-sp-01 \n", coding_plan)
        self.ioc.validate_api_key_for_billing("payg", "  sk-payg-01  ", self.ioc.BILLING_PLANS["payg"])

    def test_build_config_and_preflight_use_stripped_api_key_header(self) -> None:
        bad_coding = self._parse_args("--billing", "coding", "--api-key", "  sk-payg-01\n")
        with patch.dict(os.environ, {}, clear=True), self.assertRaises(SystemExit) as raised:
            self.ioc.build_config(bad_coding)
        self.assertIn("Coding Plan dedicated key", str(raised.exception))
        good_coding = self._parse_args("--billing", "coding", "--api-key", " \t sk-sp-01 \r\n")
        with patch.dict(os.environ, {}, clear=True):
            config, metadata = self.ioc.build_config(good_coding)
        self.assertEqual(config["models"]["providers"]["bailian-coding-plan"]["apiKey"], "sk-sp-01")
        self.assertEqual(metadata["api_key"], "sk-sp-01")
        captured_headers, response_mock = {}, MagicMock()
        response_mock.__enter__.return_value.read.return_value = b"{}"
        with redirect_stdout(io.StringIO()), patch.object(
            self.ioc.urllib.request.OpenerDirector, "open",
            side_effect=lambda req, timeout=0: (captured_headers.update(dict(req.header_items())), response_mock)[1],
        ):
            self.ioc.preflight_model_call(good_coding, metadata)
        self.assertEqual(captured_headers.get("X-api-key"), "sk-sp-01")

    def test_build_config_and_preflight_strip_base_url_and_reject_invalid_before_urlopen(self) -> None:
        padded = self._parse_args(
            "--billing", "coding", "--api-key", " \t sk-sp-01 \r\n",
            "--base-url", " \t https://custom.example.invalid/apps/anthropic \r\n",
        )
        with patch.dict(os.environ, {}, clear=True):
            config, metadata = self.ioc.build_config(padded)
        self.assertEqual(config["models"]["providers"]["bailian-coding-plan"]["baseUrl"], "https://custom.example.invalid/apps/anthropic")
        self.assertEqual(metadata["base_url"], "https://custom.example.invalid/apps/anthropic")
        captured_requests, response_mock = [], MagicMock()
        response_mock.__enter__.return_value.read.return_value = b"{}"
        with redirect_stdout(io.StringIO()), patch.object(
            self.ioc.urllib.request.OpenerDirector, "open",
            side_effect=lambda req, timeout=0: (captured_requests.append((req.full_url, dict(req.header_items()))), response_mock)[1],
        ):
            self.ioc.preflight_model_call(padded, metadata)
        self.assertEqual(captured_requests[0][0], "https://custom.example.invalid/apps/anthropic/v1/messages")
        self.assertEqual(captured_requests[0][1].get("X-api-key"), "sk-sp-01")
        for bad_url in ("   \t\n", "https://example.invalid/a\nb", "file:///etc/passwd", "http://:8080/v1"):
            with self.subTest(bad_url=bad_url), patch.dict(os.environ, {}, clear=True), self.assertRaises(SystemExit) as raised:
                self.ioc.build_config(self._parse_args("--api-key", "sk-sp-01", "--base-url", bad_url))
            self.assertIn("--base-url", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
