#!/usr/bin/env python3
"""Offline regression tests for explicit model errors in HTTP 200 replies."""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import io
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-openclaw/scripts/install_openclaw.py"


def _load_installer():
    spec = importlib.util.spec_from_file_location("oc_http200_err_installer", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _metadata() -> dict[str, str]:
    return {
        "api": "anthropic-messages",
        "base_url": "https://example.invalid/apps/anthropic",
        "model_id": "lab-model",
        "api_key": "placeholder-key",
        "billing": "payg",
        "api_key_url": "https://example.invalid/key",
        "model_catalog_url": "https://example.invalid/models",
    }


class _Response:
    def __init__(self, body: bytes | str | None) -> None:
        self.body = body
        self.read_sizes: list[int | None] = []

    def __enter__(self) -> "_Response":
        return self

    def __exit__(self, *_args: object) -> bool:
        return False

    def read(self, size: int | None = None) -> bytes | str | None:
        self.read_sizes.append(size)
        if self.body is None or size is None or size < 0:
            return self.body
        return self.body[:size]


class OpenClawHttp200ErrorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.installer = _load_installer()

    def _run(
        self, body: bytes | str | None, *, api: str = "anthropic-messages"
    ) -> tuple[SystemExit | None, str, _Response]:
        response = _Response(body)
        args = argparse.Namespace(skip_preflight=False, preflight_timeout=2)
        metadata = _metadata()
        metadata["api"] = api
        output = io.StringIO()
        caught: SystemExit | None = None
        with (
            mock.patch.object(
                self.installer.urllib.request.OpenerDirector,
                "open",
                return_value=response,
            ),
            contextlib.redirect_stdout(output),
        ):
            try:
                self.installer.preflight_model_call(args, metadata)
            except SystemExit as exc:
                caught = exc
        return caught, output.getvalue(), response

    def test_type_error_with_nested_message_fails_http_200(self) -> None:
        body = b'{"type":"error","error":{"message":"unknown model"}}'
        error, output, response = self._run(body)
        self.assertIsNotNone(error)
        self.assertIn("HTTP 200", str(error))
        self.assertIn("unknown model", str(error))
        self.assertIn("explicit model error", str(error))
        self.assertNotIn("[OK]", output)
        self.assertEqual(response.read_sizes, [self.installer.PREFLIGHT_REPLY_LIMIT + 1])

    def test_top_level_error_object_without_type_is_explicit(self) -> None:
        body = '{"error":{"code":"MODEL_NOT_FOUND","message":"not enabled"}}'
        error, output, _ = self._run(body)
        self.assertIsNotNone(error)
        self.assertIn("not enabled", str(error))
        self.assertNotIn("[OK]", output)

    def test_top_level_error_string_is_reported_without_json_wrapper(self) -> None:
        error, output, _ = self._run('{"type":"error","error":"unknown model"}')
        self.assertIsNotNone(error)
        self.assertIn("provider message: unknown model", str(error))
        self.assertNotIn('{\\"error\\"', str(error))
        self.assertNotIn("[OK]", output)


    def test_normal_anthropic_message_still_succeeds(self) -> None:
        body = {"type": "message", "role": "assistant", "content": []}
        error, output, _ = self._run(json.dumps(body))
        self.assertIsNone(error)
        self.assertIn("[OK] API key, baseUrl, and model id accepted", output)

    def test_unknown_model_text_in_normal_content_is_not_guessed_as_error(self) -> None:
        body = {
            "type": "message",
            "content": [{"type": "text", "text": "unknown model is only a topic"}],
        }
        error, output, _ = self._run(json.dumps(body))
        self.assertIsNone(error)
        self.assertIn("[OK]", output)

    def test_empty_json_success_is_preserved(self) -> None:
        error, output, _ = self._run(b"{}")
        self.assertIsNone(error)
        self.assertIn("[OK]", output)

    def test_malformed_json_is_not_treated_as_explicit_error(self) -> None:
        error, output, _ = self._run(b'{"type":"error","error":')
        self.assertIsNone(error)
        self.assertIn("[OK]", output)

    def test_truncated_explicit_error_is_not_parsed(self) -> None:
        prefix = b'{"type":"error","error":{"message":"'
        body = prefix + (b"x" * self.installer.PREFLIGHT_REPLY_LIMIT)
        error, output, response = self._run(body)
        self.assertIsNone(error)
        self.assertIn("[OK]", output)
        self.assertEqual(response.read_sizes, [self.installer.PREFLIGHT_REPLY_LIMIT + 1])

    def test_bounded_reader_accepts_text_and_empty_values(self) -> None:
        response = _Response("text reply")
        text, truncated = self.installer._read_preflight_reply(response, limit=4)
        self.assertEqual(text, "text")
        self.assertTrue(truncated)
        empty, truncated = self.installer._read_preflight_reply(_Response(None), limit=4)
        self.assertEqual(empty, "")
        self.assertFalse(truncated)

    def test_explicit_detector_requires_complete_json(self) -> None:
        error_body = '{"type":"error","error":{"message":"bad"}}'
        self.assertEqual(self.installer._explicit_model_error(error_body, complete=False), "")
        self.assertEqual(self.installer._explicit_model_error("plain text"), "")
        message = '{"type":"message","content":[{"text":"bad"}]}'
        self.assertEqual(self.installer._explicit_model_error(message), "")

    def test_explicit_message_is_limited_to_500_characters(self) -> None:
        long_message = "m" * 900
        error, _output, _ = self._run(
            json.dumps({"type": "error", "error": {"message": long_message}})
        )
        self.assertIsNotNone(error)
        provider_line = next(
            line for line in str(error).splitlines() if "provider message:" in line
        )
        self.assertLessEqual(len(provider_line.split("provider message: ", 1)[1]), 500)


if __name__ == "__main__":
    unittest.main()
