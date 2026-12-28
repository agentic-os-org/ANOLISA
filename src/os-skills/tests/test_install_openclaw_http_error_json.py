#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for resilient JSON error parsing in install_openclaw.py.

Verifies `extract_error_message()` and `preflight_model_call()` fall back to the
raw response body truncated to 500 characters when an HTTP error payload raises
`ValueError` (including oversized integers exceeding `sys.get_int_max_str_digits()`),
`RecursionError` during decoding or formatting, or `TypeError`/`ValueError`/
`RecursionError` during `json.dumps()`. Deterministic mocks avoid relying on
interpreter-specific parser recursion limits across Python 3.8 through 3.15+.
"""

from __future__ import annotations

import argparse, contextlib, importlib.util, io, json, sys, unittest, urllib.error
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-openclaw/scripts/install_openclaw.py"
REAL_JSON_DUMPS = json.dumps


def _load_installer():
    spec = importlib.util.spec_from_file_location("install_openclaw_http_error_json", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _metadata(base_url: str = "https://dashscope.aliyuncs.com/apps/anthropic") -> dict[str, str]:
    return {"api": "anthropic-messages", "base_url": base_url, "model_id": "qwen3.6-plus", "api_key": "test-placeholder-key", "billing": "payg", "api_key_url": "https://example.invalid/key", "model_catalog_url": "https://example.invalid/models"}


def _fail_error_dumps(exc: Exception):
    def _wrapped(obj, *args, **kwargs):
        if kwargs.get("ensure_ascii") is False:
            raise exc
        return REAL_JSON_DUMPS(obj, *args, **kwargs)
    return _wrapped


class _UnstringableValue:
    def __init__(self, exc: Exception) -> None: self._exc = exc
    def __bool__(self) -> bool: return True
    def __str__(self) -> str: raise self._exc


class TestOpenClawHttpErrorJsonExtraction(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.ioc = _load_installer()

    def test_extract_error_message_normal_json_and_plain_text_controls(self) -> None:
        self.assertEqual(self.ioc.extract_error_message(""), "")
        self.assertEqual(self.ioc.extract_error_message("   \r\n\t  "), "")
        cases = (
            ('{"error": {"message": "Incorrect API key provided"}}', "Incorrect API key provided"),
            ('{"error": {"msg": "Quota exceeded for workspace"}}', "Quota exceeded for workspace"),
            ('{"error": {"description": "Model not enabled"}}', "Model not enabled"),
            ('{"error": {"message": "", "msg": "Fallback nested msg"}}', "Fallback nested msg"),
            ('{"message": "Top-level error message"}', "Top-level error message"),
            ('{"msg": "Top-level msg field"}', "Top-level msg field"),
            ('{"description": "Top-level description"}', "Top-level description"),
            ('{"request_id": "req-987654321"}', "req-987654321"),
            ('{"error": "rate_limited"}', "rate_limited"),
            ('{"error": "模型不可用"}', "模型不可用"),
            ('{"error": ""}', '{"error": ""}'),




            ('["bad", "payload"]', '["bad", "payload"]'),
            ("null", "null"),
            ('{"code": "InvalidParameter", "detail": "模型不可用"}', '{"code": "InvalidParameter", "detail": "模型不可用"}'),
            ("  <html><body>502 Bad Gateway</body></html> \n", "<html><body>502 Bad Gateway</body></html>"),
        )
        for body, expected in cases:
            with self.subTest(body=body):
                self.assertEqual(self.ioc.extract_error_message(body), expected)
        long_plain = "  " + ("upstream-gateway-error-" * 40) + "  "
        self.assertEqual(self.ioc.extract_error_message(long_plain), long_plain.strip()[:500])
        long_error = json.dumps({"error": "e" * 700})
        self.assertEqual(self.ioc.extract_error_message(long_error), "e" * 500)
        long_json = json.dumps({"detail": "z" * 700})
        self.assertEqual(self.ioc.extract_error_message(long_json), long_json[:500])

    def test_extract_error_message_handles_oversized_integer_and_loads_errors(self) -> None:
        oversized_body = "  " + '{"error": ' + ("9" * 5000) + "}  "
        expected_oversized = oversized_body.strip()[:500]
        if hasattr(sys, "set_int_max_str_digits"):
            self.assertEqual(self.ioc.extract_error_message(oversized_body), expected_oversized)
        nested_body = " \t " + ("[" * 600) + ("]" * 600) + " \n"
        for body, exc in (
            (oversized_body, ValueError("Exceeds the limit (4300 digits) for integer string conversion")),
            (nested_body, RecursionError("maximum recursion depth exceeded")),
            (nested_body, ValueError("integer string conversion limit exceeded")),
        ):
            with self.subTest(exc=type(exc).__name__, sample=body[:24]), mock.patch.object(self.ioc.json, "loads", side_effect=exc):
                self.assertEqual(self.ioc.extract_error_message(body), body.strip()[:500])

    def test_extract_error_message_handles_json_dumps_and_str_fallback_errors(self) -> None:
        raw_body = "  " + '{"code": 500, "extra": "' + ("a" * 600) + '"}  '
        expected = raw_body.strip()[:500]
        for exc in (
            RecursionError("maximum recursion depth exceeded while encoding JSON"),
            ValueError("Circular reference detected while serializing response payload"),
            TypeError("Object of type object is not JSON serializable"),
        ):
            with self.subTest(dumps_exc=type(exc).__name__), mock.patch.object(self.ioc.json, "dumps", side_effect=exc):
                self.assertEqual(self.ioc.extract_error_message(raw_body), expected)
        for field_payload in (
            {"error": {"message": _UnstringableValue(RecursionError("deep nested message repr"))}},
            {"error": {"msg": _UnstringableValue(ValueError("exceeds integer digit limit"))}},
            {"message": _UnstringableValue(RecursionError("deep top-level message repr"))},
            {"request_id": _UnstringableValue(ValueError("cannot stringify request identifier"))},
        ):
            with self.subTest(keys=tuple(field_payload.keys())), mock.patch.object(self.ioc.json, "loads", return_value=field_payload):
                self.assertEqual(self.ioc.extract_error_message(raw_body), expected)

    def test_preflight_model_call_reports_system_exit_on_http_error_json_failures(self) -> None:
        args = argparse.Namespace(skip_preflight=False, preflight_timeout=5)
        metadata = _metadata("https://provider.example.invalid/apps/anthropic")
        endpoint = self.ioc.anthropic_messages_url(metadata["base_url"])
        oversized_body = "  " + '{"error": ' + ("9" * 5000) + "}  "
        raw_dumps_body = "  " + '{"status": "fail", "trace": "' + ("b" * 600) + '"}  '
        scenarios = [
            ("mocked_loads_value_error", 400, oversized_body, mock.patch.object(self.ioc.json, "loads", side_effect=ValueError("Exceeds the limit (4300 digits)"))),
            ("mocked_loads_recursion_error", 429, " " + ("[" * 600) + ("]" * 600) + " ", mock.patch.object(self.ioc.json, "loads", side_effect=RecursionError("maximum recursion depth exceeded"))),
            ("mocked_dumps_recursion_error", 502, raw_dumps_body, mock.patch.object(self.ioc.json, "dumps", side_effect=_fail_error_dumps(RecursionError("deep dumps")))),
            ("mocked_dumps_value_error", 401, raw_dumps_body, mock.patch.object(self.ioc.json, "dumps", side_effect=_fail_error_dumps(ValueError("digit limit in dumps")))),
            ("mocked_dumps_type_error", 404, raw_dumps_body, mock.patch.object(self.ioc.json, "dumps", side_effect=_fail_error_dumps(TypeError("not serializable")))),
        ]
        if hasattr(sys, "set_int_max_str_digits"):
            scenarios.append(("real_oversized_int_loads", 400, oversized_body, None))
        for label, status, body_text, extra_patch in scenarios:
            with self.subTest(scenario=label, status=status):
                http_err = urllib.error.HTTPError(endpoint, status, "Error", hdrs=None, fp=io.BytesIO(body_text.encode("utf-8")))
                with contextlib.ExitStack() as stack:
                    stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                    stack.enter_context(mock.patch.object(self.ioc.urllib.request.OpenerDirector, "open", side_effect=http_err))
                    if extra_patch is not None:
                        stack.enter_context(extra_patch)
                    with self.assertRaises(SystemExit) as raised:
                        self.ioc.preflight_model_call(args, metadata)
                msg = str(raised.exception)
                self.assertIn(f"HTTP {status} from {endpoint}", msg)
                self.assertIn(f"provider message: {body_text.strip()[:500]}", msg)
                self.assertIn(f"hint: {self.ioc.preflight_hint(status, metadata)}", msg)
                self.assertIn("--skip-preflight", msg)


if __name__ == "__main__":
    unittest.main()
