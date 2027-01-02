#!/usr/bin/env python3
"""Deep JSON input must stay on the hook's existing fail-open path."""

from __future__ import annotations

import importlib.util
import io
import os
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import patch

ADAPTERS = Path(__file__).resolve().parents[1] / "adapters" / "tokenless"
sys.path[:0] = [str(ADAPTERS / "common" / "hooks"), str(ADAPTERS)]

import hook_runtime
import hook_utils
import schema_runtime


def _load_hermes():
    spec = importlib.util.spec_from_file_location(
        "hermes_plugin_deep_json", ADAPTERS / "hermes" / "__init__.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class DeepJsonHookTests(unittest.TestCase):
    @staticmethod
    def deep_payload() -> str:
        return "[" * 20000 + "]" * 20000

    def test_read_json_stream_rejects_deep_payload(self):
        ok, doc = hook_runtime._read_json_stream(io.StringIO(self.deep_payload()))
        self.assertFalse(ok)
        self.assertIsNone(doc)
        self.assertIsNone(hook_utils.try_parse_json(self.deep_payload()))

    def test_pre_tool_skips_deep_payload(self):
        with patch.object(sys, "stdin", io.StringIO(self.deep_payload())):
            with self.assertRaises(SystemExit), redirect_stdout(io.StringIO()):
                hook_runtime.pre_tool(object(), "qwenwork")

    def test_post_tool_skips_deep_payload(self):
        with patch.object(sys, "stdin", io.StringIO(self.deep_payload())):
            with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
                hook_runtime.post_tool(object(), "qwenwork")

    def test_schema_runtime_skips_deep_payload(self):
        with patch.object(sys, "stdin", io.StringIO(self.deep_payload())), patch.object(
            schema_runtime, "resolve_binary", return_value="/bin/true"
        ), patch.object(schema_runtime, "warn"), redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                schema_runtime.before_model(SimpleNamespace(schema_input=lambda _: None), "qwenwork")

    @unittest.skipUnless(hasattr(os, "getuid"), "Hermes plugin needs POSIX trust checks")
    def test_hermes_protocol_status_defaults_on_deep_json(self):
        result = "[" * 20000 + "]" * 20000
        self.assertEqual(_load_hermes()._protocol_status(None, result), "success")


if __name__ == "__main__":
    unittest.main()
